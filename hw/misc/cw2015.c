/*
 * CellWise CW2015 fuel gauge (EEGOREAD A4)
 *
 * VERSION, VCELL, SOC, RRT/ALRT, CONFIG and MODE per CW2015-DS V2.1.
 * Emulate a battery-backed gauge with the version observed on the A4
 * and a synthetic resident BATINFO profile. Voltage and charge come
 * from QOM, with a nominal 20 h runtime at full charge. No cell model:
 * quick start resamples immediately, sleep freezes measurements.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "hw/i2c/i2c.h"

#define TYPE_CW2015 "cw2015"
OBJECT_DECLARE_SIMPLE_TYPE(CW2015State, CW2015)

#define CW_VERSION      0x00
#define CW_VCELL        0x02
#define CW_SOC          0x04
#define CW_RRT          0x06
#define CW_CONFIG       0x08
#define CW_MODE         0x0a
#define CW_BATINFO      0x10

#define CW_ALERT        0x80
#define CW_UFG          0x02
#define CW_SLEEP        0xc0
#define CW_QUICK_START  0x30
#define CW_POR          0x0f

struct CW2015State {
    I2CSlave parent_obj;
    uint8_t regs[CW_BATINFO + 64];
    uint8_t ptr;
    bool ptr_next;
    uint8_t soc;
    uint16_t voltage_mv;
    bool low;
};

static void cw2015_sample(CW2015State *s)
{
    uint8_t mode = s->regs[CW_MODE];
    unsigned soc = MIN(s->soc, 100);
    unsigned vcell = (s->voltage_mv * 1000 + 152) / 305;
    bool low = soc <= (s->regs[CW_CONFIG] >> 3);
    bool alert = s->regs[CW_RRT] & CW_ALERT;

    if ((mode & CW_SLEEP) == CW_SLEEP || (mode & CW_POR) == CW_POR) {
        return;
    }
    stw_be_p(&s->regs[CW_VCELL], MIN(vcell, 0x3fff));
    stw_be_p(&s->regs[CW_SOC], soc << 8);
    stw_be_p(&s->regs[CW_RRT], soc * 12);
    if (alert || (low && !s->low)) {
        s->regs[CW_RRT] |= CW_ALERT;
    }
    s->low = low;
}

static void cw2015_mode(CW2015State *s, uint8_t mode)
{
    if ((mode & CW_POR) == CW_POR) {
        /* The model and its update flag survive the driver's POR pulse. */
        memset(&s->regs[CW_VCELL], 0, CW_CONFIG - CW_VCELL);
        s->regs[CW_CONFIG] = 0x18 | (s->regs[CW_CONFIG] & CW_UFG);
        s->low = false;
    } else if ((mode & CW_QUICK_START) == CW_QUICK_START) {
        mode &= ~CW_QUICK_START;
    }
    s->regs[CW_MODE] = mode;
    cw2015_sample(s);
}

static int cw2015_event(I2CSlave *i2c, enum i2c_event event)
{
    CW2015State *s = CW2015(i2c);

    if (event == I2C_START_SEND) {
        s->ptr_next = true;
    }
    if (event == I2C_START_RECV || event == I2C_START_SEND) {
        cw2015_sample(s);
    }
    return 0;
}

static uint8_t cw2015_recv(I2CSlave *i2c)
{
    CW2015State *s = CW2015(i2c);
    uint8_t reg = s->ptr++;

    return reg < sizeof(s->regs) ? s->regs[reg] : 0;
}

static int cw2015_send(I2CSlave *i2c, uint8_t data)
{
    CW2015State *s = CW2015(i2c);
    uint8_t reg;

    if (s->ptr_next) {
        s->ptr_next = false;
        s->ptr = data;
        return 0;
    }
    reg = s->ptr++;
    if (reg == CW_MODE) {
        cw2015_mode(s, data);
    } else if (reg == CW_CONFIG) {
        s->regs[reg] = data & (0xf8 | CW_UFG);
    } else if (reg == CW_RRT && !(data & CW_ALERT)) {
        s->regs[reg] &= ~CW_ALERT;
    } else if (reg >= CW_BATINFO && reg < sizeof(s->regs)) {
        s->regs[reg] = data;
    }
    return 0;
}

static void cw2015_init(Object *obj)
{
    CW2015State *s = CW2015(obj);
    static const uint8_t profile[64] = {
        0x17, 0x66, 0x7e, 0x71, 0x67, 0x60, 0x58, 0x50,
        0x4c, 0x47, 0x43, 0x40, 0x3e, 0x3b, 0x38, 0x36,
        0x34, 0x31, 0x2c, 0x24, 0x1f, 0x1b, 0x17, 0x14,
        0x12, 0x10, 0x0f, 0x0d, 0x0c, 0x0a, 0x09, 0x07,
        0x06, 0x08, 0x0a, 0x0d, 0x10, 0x14, 0x19, 0x1f,
        0x26, 0x2e, 0x37, 0x42, 0x50, 0x60, 0x74, 0x8c,
        0xa8, 0xc9, 0xe7, 0x19, 0x40, 0x72, 0x23, 0x94,
        0x82, 0x31, 0x0b, 0x54, 0x62, 0x91, 0x24, 0x16,
    };

    memcpy(&s->regs[CW_BATINFO], profile, sizeof(profile));
    s->regs[CW_VERSION] = 0x73;
    s->regs[CW_CONFIG] = 0x18 | CW_UFG;
    s->soc = 80;
    s->voltage_mv = 3950;
    object_property_add_uint8_ptr(obj, "soc", &s->soc, OBJ_PROP_FLAG_READWRITE);
    object_property_add_uint16_ptr(obj, "voltage-mv", &s->voltage_mv,
                                   OBJ_PROP_FLAG_READWRITE);
}

static void cw2015_class_init(ObjectClass *klass, const void *data)
{
    I2CSlaveClass *sc = I2C_SLAVE_CLASS(klass);

    sc->event = cw2015_event;
    sc->recv = cw2015_recv;
    sc->send = cw2015_send;
}

static const TypeInfo cw2015_info = {
    .name = TYPE_CW2015,
    .parent = TYPE_I2C_SLAVE,
    .instance_size = sizeof(CW2015State),
    .instance_init = cw2015_init,
    .class_init = cw2015_class_init,
};

static void cw2015_register_types(void)
{
    type_register_static(&cw2015_info);
}

type_init(cw2015_register_types)
