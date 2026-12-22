/*
 * Sensirion SHT4x temperature and humidity sensor (Sticky: SHT40).
 * Single-shot reads, serial number, CRC, soft reset and heater commands
 * use the SHT4x datasheet's typical timings. Samples are taken at command
 * time. No noise or heater-induced change of the ambient readings.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "hw/i2c/i2c.h"
#include "qapi/visitor.h"

#define TYPE_SHT4X "sht4x"
OBJECT_DECLARE_SIMPLE_TYPE(SHT4xState, SHT4X)

struct SHT4xState {
    I2CSlave parent_obj;
    int32_t temperature_mc;
    int32_t humidity_mpct;
    int64_t ready_us;
    uint8_t reply[6];
    unsigned pos;
    bool pending;
    bool powered;
};

static void sht4x_word(uint8_t *dst, uint16_t value)
{
    uint8_t crc = 0xff;

    stw_be_p(dst, value);
    for (int i = 0; i < 2; i++) {
        crc ^= dst[i];
        for (int j = 0; j < 8; j++) {
            crc = (crc << 1) ^ (crc & 0x80 ? 0x31 : 0);
        }
    }
    dst[2] = crc;
}

static int sht4x_event(I2CSlave *dev, enum i2c_event event)
{
    SHT4xState *s = SHT4X(dev);

    if ((event == I2C_START_SEND || event == I2C_START_RECV) &&
        (!s->powered || qemu_clock_get_us(QEMU_CLOCK_VIRTUAL) < s->ready_us)) {
        return -1;
    }
    if (event == I2C_START_RECV) {
        if (!s->pending) {
            return -1;
        }
        s->pending = false;
        s->pos = 0;
    }
    return 0;
}

static int sht4x_send(I2CSlave *dev, uint8_t cmd)
{
    SHT4xState *s = SHT4X(dev);
    int64_t now = qemu_clock_get_us(QEMU_CLOCK_VIRTUAL);
    int64_t temp = CLAMP(s->temperature_mc, -45000, 130000);
    int64_t rh = CLAMP(s->humidity_mpct, 0, 100000);
    int delay_us;

    if (now < s->ready_us) {
        return -1;
    }
    switch (cmd) {
    case 0x94:
        s->pending = false;
        s->ready_us = now + 1000;
        return 0;
    case 0x89:
        sht4x_word(s->reply, 0x5348);
        sht4x_word(s->reply + 3, 0x5440);
        s->pending = true;
        return 0;
    case 0xfd:
        delay_us = 6900;
        break;
    case 0xf6:
        delay_us = 3700;
        break;
    case 0xe0:
        delay_us = 1300;
        break;
    case 0x39:
    case 0x2f:
    case 0x1e:
        delay_us = 1000000;
        break;
    case 0x32:
    case 0x24:
    case 0x15:
        delay_us = 100000;
        break;
    default:
        return -1;
    }
    sht4x_word(s->reply, ((temp + 45000) * 65535 + 87500) / 175000);
    sht4x_word(s->reply + 3, ((rh + 6000) * 65535 + 62500) / 125000);
    s->pending = true;
    s->ready_us = now + delay_us;
    return 0;
}

static uint8_t sht4x_recv(I2CSlave *dev)
{
    SHT4xState *s = SHT4X(dev);

    return s->pos < sizeof(s->reply) ? s->reply[s->pos++] : 0xff;
}

static void sht4x_power(void *opaque, int n, int level)
{
    SHT4xState *s = opaque;

    s->powered = level;
    if (!level) {
        s->pending = false;
        s->ready_us = 0;
    }
}

static void sht4x_environment(Object *obj, Visitor *v, const char *name,
                              void *opaque, Error **errp)
{
    visit_type_int32(v, name, opaque, errp);
}

static void sht4x_init(Object *obj)
{
    SHT4xState *s = SHT4X(obj);

    s->temperature_mc = 23000;
    s->humidity_mpct = 45000;
    s->powered = true;
    qdev_init_gpio_in_named(DEVICE(obj), sht4x_power, "power", 1);
    object_property_add(obj, "temperature-mc", "int32", sht4x_environment,
                        sht4x_environment, NULL, &s->temperature_mc);
    object_property_add(obj, "humidity-mpct", "int32", sht4x_environment,
                        sht4x_environment, NULL, &s->humidity_mpct);
}

static void sht4x_class_init(ObjectClass *klass, const void *data)
{
    I2CSlaveClass *sc = I2C_SLAVE_CLASS(klass);

    sc->event = sht4x_event;
    sc->send = sht4x_send;
    sc->recv = sht4x_recv;
}

static const TypeInfo sht4x_types[] = {
    {
        .name = TYPE_SHT4X,
        .parent = TYPE_I2C_SLAVE,
        .instance_size = sizeof(SHT4xState),
        .instance_init = sht4x_init,
        .class_init = sht4x_class_init,
    },
};

DEFINE_TYPES(sht4x_types)
