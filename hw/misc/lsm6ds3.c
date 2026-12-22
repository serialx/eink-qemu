/*
 * ST LSM6DS3TR-C on the Sticky's I2C sensor bus.
 * CTRL1_XL/CTRL2_G set sample rate and range, CTRL3_C handles BDU, IF_INC
 * and reset. STATUS_REG and the temperature/gyro/accel outputs are sampled
 * lazily on reads. FIFO stays empty. Interrupt, wake and tilt configuration
 * are storage only. No noise, filtering or embedded function processing.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "hw/i2c/i2c.h"
#include "qapi/visitor.h"

#define TYPE_LSM6DS3 "lsm6ds3"
OBJECT_DECLARE_SIMPLE_TYPE(LSM6DS3State, LSM6DS3)

#define WHO_AM_I        0x0f
#define CTRL1_XL        0x10
#define CTRL2_G         0x11
#define CTRL3_C         0x12
#define SW_RESET        BIT(0)
#define BLE             BIT(1)
#define IF_INC          BIT(2)
#define BDU             BIT(6)
#define CTRL6_C         0x15
#define XL_HM_MODE      BIT(4)
#define STATUS_REG      0x1e
#define OUT_TEMP        0x20
#define OUT_G           0x22
#define OUT_XL          0x28
#define FIFO_STATUS2    0x3b

enum {
    LSM6DS3_ACCEL,
    LSM6DS3_GYRO,
    LSM6DS3_TEMP,
    N_SENSORS,
};

struct LSM6DS3State {
    I2CSlave parent_obj;
    int32_t accel[3];
    int32_t gyro[3];
    uint8_t regs[128];
    uint8_t ptr;
    bool ptr_next;
    bool powered;
    int64_t next_ns[N_SENSORS];
    uint8_t partial[7];
};

static void lsm6ds3_reset(LSM6DS3State *s)
{
    memset(s->regs, 0, sizeof(s->regs));
    memset(s->next_ns, 0, sizeof(s->next_ns));
    memset(s->partial, 0, sizeof(s->partial));
    s->regs[WHO_AM_I] = 0x6a;
    s->regs[CTRL3_C] = IF_INC;
    s->regs[FIFO_STATUS2] = BIT(4); /* FIFO_EMPTY */
    s->ptr = 0;
    s->ptr_next = false;
}

static void lsm6ds3_power(void *opaque, int n, int level)
{
    LSM6DS3State *s = opaque;

    s->powered = level;
    if (!level) {
        lsm6ds3_reset(s);
    }
}

static void lsm6ds3_output(LSM6DS3State *s, unsigned reg, int32_t value,
                           int sensitivity)
{
    int64_t raw = ((int64_t)value * 1000 +
                   (value < 0 ? -sensitivity : sensitivity) / 2) / sensitivity;

    if ((s->regs[CTRL3_C] & BDU) && s->partial[(reg - OUT_TEMP) / 2]) {
        return;
    }
    raw = CLAMP(raw, INT16_MIN, INT16_MAX);
    if (s->regs[CTRL3_C] & BLE) {
        stw_be_p(&s->regs[reg], raw);
    } else {
        stw_le_p(&s->regs[reg], raw);
    }
}

static bool lsm6ds3_due(LSM6DS3State *s, int sensor, int rate_mhz, int64_t now)
{
    int64_t period;

    if (!rate_mhz || now < s->next_ns[sensor]) {
        return false;
    }
    period = 1000000000000LL / rate_mhz;
    s->next_ns[sensor] = now + period - (now - s->next_ns[sensor]) % period;
    s->regs[STATUS_REG] |= BIT(sensor);
    return true;
}

static void lsm6ds3_sample(LSM6DS3State *s)
{
    static const int rates_mhz[16] = {
        0, 12500, 26000, 52000, 104000, 208000, 416000, 833000,
        1660000, 3330000, 6660000,
    };
    /* ST mechanical characteristics: micro-g and micro-dps per LSB. */
    static const int accel_scale[] = { 61, 488, 122, 244 };
    static const int gyro_scale[] = { 8750, 17500, 35000, 70000 };
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    uint8_t xl = s->regs[CTRL1_XL];
    uint8_t g = s->regs[CTRL2_G];
    int accel_rate = rates_mhz[xl >> 4];
    int gyro_rate = rates_mhz[g >> 4];

    if ((xl >> 4) == 11) {
        accel_rate = (s->regs[CTRL6_C] & XL_HM_MODE) ? 1600 : 12500;
    }

    if (lsm6ds3_due(s, LSM6DS3_ACCEL, accel_rate, now)) {
        for (int i = 0; i < 3; i++) {
            lsm6ds3_output(s, OUT_XL + 2 * i, s->accel[i],
                           accel_scale[(xl >> 2) & 3]);
        }
    }
    if (lsm6ds3_due(s, LSM6DS3_GYRO, gyro_rate, now)) {
        int scale = g & BIT(1) ? 4375 : gyro_scale[(g >> 2) & 3];

        for (int i = 0; i < 3; i++) {
            lsm6ds3_output(s, OUT_G + 2 * i, s->gyro[i], scale);
        }
    }
    if (accel_rate || gyro_rate) {
        /* Temperature stays at the 25 C zero point. */
        lsm6ds3_due(s, LSM6DS3_TEMP, 52000, now);
    }
}

static int lsm6ds3_event(I2CSlave *dev, enum i2c_event event)
{
    LSM6DS3State *s = LSM6DS3(dev);

    if (!s->powered) {
        return -1;
    }
    if (event == I2C_START_SEND) {
        s->ptr_next = true;
    } else if (event == I2C_START_RECV) {
        lsm6ds3_sample(s);
    }
    return 0;
}

static uint8_t lsm6ds3_reg(LSM6DS3State *s)
{
    uint8_t reg = s->ptr;

    if (s->regs[CTRL3_C] & IF_INC) {
        s->ptr = (reg + 1) & 0x7f;
    }
    return reg;
}

static uint8_t lsm6ds3_recv(I2CSlave *dev)
{
    LSM6DS3State *s = LSM6DS3(dev);
    uint8_t reg = lsm6ds3_reg(s);

    if (reg >= OUT_TEMP && reg < OUT_XL + 6) {
        uint8_t *partial = &s->partial[(reg - OUT_TEMP) / 2];
        int sensor = reg >= OUT_XL ? LSM6DS3_ACCEL : reg >= OUT_G ? LSM6DS3_GYRO : LSM6DS3_TEMP;

        *partial |= BIT(reg & 1);
        if (*partial == 3) {
            *partial = 0;
            s->regs[STATUS_REG] &= ~BIT(sensor);
        }
    }
    return s->regs[reg];
}

static int lsm6ds3_send(I2CSlave *dev, uint8_t data)
{
    LSM6DS3State *s = LSM6DS3(dev);
    uint8_t reg;

    if (s->ptr_next) {
        s->ptr_next = false;
        s->ptr = data & 0x7f;
        return 0;
    }
    reg = lsm6ds3_reg(s);
    if (reg == CTRL3_C && (data & SW_RESET)) {
        lsm6ds3_reset(s);
    } else if (reg != WHO_AM_I && (reg < 0x1b || reg >= 0x58)) {
        s->regs[reg] = data;
        if (reg == CTRL1_XL || reg == CTRL2_G) {
            int sensor = reg == CTRL1_XL ? LSM6DS3_ACCEL : LSM6DS3_GYRO;

            s->next_ns[sensor] = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
            s->regs[STATUS_REG] &= ~BIT(sensor);
            if (!((s->regs[CTRL1_XL] | s->regs[CTRL2_G]) & 0xf0)) {
                s->regs[STATUS_REG] = 0;
            }
        }
    }
    return 0;
}

static void lsm6ds3_axis(Object *obj, Visitor *v, const char *name,
                         void *opaque, Error **errp)
{
    visit_type_int32(v, name, opaque, errp);
}

static void lsm6ds3_init(Object *obj)
{
    LSM6DS3State *s = LSM6DS3(obj);

    lsm6ds3_reset(s);
    s->powered = true;
    qdev_init_gpio_in_named(DEVICE(obj), lsm6ds3_power, "power", 1);
    /* Seeed: -Y portrait, -X landscape. Reverse the sign for 180 degrees. */
    s->accel[1] = -1000;
    for (int i = 0; i < 3; i++) {
        g_autofree char *a = g_strdup_printf("accel-%c-mg", 'x' + i);
        g_autofree char *g = g_strdup_printf("gyro-%c-mdps", 'x' + i);

        object_property_add(obj, a, "int32", lsm6ds3_axis, lsm6ds3_axis,
                            NULL, &s->accel[i]);
        object_property_add(obj, g, "int32", lsm6ds3_axis, lsm6ds3_axis,
                            NULL, &s->gyro[i]);
    }
}

static void lsm6ds3_class_init(ObjectClass *klass, const void *data)
{
    I2CSlaveClass *sc = I2C_SLAVE_CLASS(klass);

    sc->event = lsm6ds3_event;
    sc->send = lsm6ds3_send;
    sc->recv = lsm6ds3_recv;
}

static const TypeInfo lsm6ds3_types[] = {
    {
        .name = TYPE_LSM6DS3,
        .parent = TYPE_I2C_SLAVE,
        .instance_size = sizeof(LSM6DS3State),
        .instance_init = lsm6ds3_init,
        .class_init = lsm6ds3_class_init,
    },
};

DEFINE_TYPES(lsm6ds3_types)
