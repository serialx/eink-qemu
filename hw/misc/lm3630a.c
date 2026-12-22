/*
 * TI LM3630A dual-bank front light (EEGOREAD A4)
 *
 * Register storage and reset values from SNVS974B, section 7.6.
 * HWEN gates I2C, software sleep takes effect immediately, and QOM
 * exposes the two brightness registers and whether each bank is lit.
 * No PWM, fault detection, ramp timing or display effect.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/module.h"
#include "hw/i2c/i2c.h"

#define TYPE_LM3630A "lm3630a"
OBJECT_DECLARE_SIMPLE_TYPE(LM3630AState, LM3630A)

#define LM_CONTROL      0x00
#define LM_CONFIG       0x01
#define LM_BOOST        0x02
#define LM_BRIGHT_A     0x03
#define LM_BRIGHT_B     0x04
#define LM_CURRENT_A    0x05
#define LM_CURRENT_B    0x06
#define LM_FAULT        0x0b
#define LM_RESET        0x0f
#define LM_REVISION     0x1f
#define LM_FILTER       0x50

#define LM_SLEEP_CMD    0x80
#define LM_SLEEP_STATUS 0x40
#define LM_ENABLE_A     0x04
#define LM_ENABLE_B     0x02
#define LM_LED2_ON_A    0x01

struct LM3630AState {
    I2CSlave parent_obj;
    uint8_t regs[LM_FILTER + 1];
    uint8_t ptr;
    bool ptr_next;
    bool enable;
};

static void lm3630a_reset(LM3630AState *s)
{
    memset(s->regs, 0, sizeof(s->regs));
    s->regs[LM_CONTROL] = LM_SLEEP_CMD | LM_SLEEP_STATUS;
    s->regs[LM_CONFIG] = 0x18;
    s->regs[LM_BOOST] = 0x38;
    s->regs[LM_CURRENT_A] = 0x1f;
    s->regs[LM_CURRENT_B] = 0x1f;
    s->regs[LM_REVISION] = 2;
    s->ptr = 0;
    s->ptr_next = false;
}

static void lm3630a_enable(void *opaque, int n, int level)
{
    LM3630AState *s = opaque;

    if (!level && s->enable) {
        lm3630a_reset(s);
    }
    s->enable = level;
}

static int lm3630a_event(I2CSlave *i2c, enum i2c_event event)
{
    LM3630AState *s = LM3630A(i2c);

    if (!s->enable && (event == I2C_START_SEND || event == I2C_START_RECV)) {
        return -1;
    }
    if (event == I2C_START_SEND) {
        s->ptr_next = true;
    }
    return 0;
}

static uint8_t lm3630a_recv(I2CSlave *i2c)
{
    LM3630AState *s = LM3630A(i2c);
    uint8_t reg = s->ptr++;

    return reg < sizeof(s->regs) ? s->regs[reg] : 0;
}

static int lm3630a_send(I2CSlave *i2c, uint8_t data)
{
    LM3630AState *s = LM3630A(i2c);
    uint8_t reg;

    if (s->ptr_next) {
        s->ptr_next = false;
        s->ptr = data;
        return 0;
    }
    reg = s->ptr++;
    if (reg == LM_CONTROL) {
        data &= 0x9f;
        if (data & LM_SLEEP_CMD) {
            data |= LM_SLEEP_STATUS;
        }
        s->regs[reg] = data;
    } else if (reg == LM_RESET && (data & 1)) {
        lm3630a_reset(s);
    } else if (reg == LM_BRIGHT_A || reg == LM_BRIGHT_B) {
        if (!(s->regs[LM_CONTROL] & LM_SLEEP_STATUS)) {
            s->regs[reg] = data;
        }
    } else if (reg <= LM_FAULT || reg == LM_FILTER) {
        s->regs[reg] = data;
    }
    return 0;
}

static bool lm3630a_bank_a_on(Object *obj, Error **errp)
{
    LM3630AState *s = LM3630A(obj);
    uint8_t ctrl = s->regs[LM_CONTROL];

    return s->enable && !(ctrl & LM_SLEEP_STATUS) &&
           (ctrl & LM_ENABLE_A) && s->regs[LM_BRIGHT_A] >= 4;
}

static bool lm3630a_bank_b_on(Object *obj, Error **errp)
{
    LM3630AState *s = LM3630A(obj);
    uint8_t ctrl = s->regs[LM_CONTROL];

    return s->enable && !(ctrl & (LM_SLEEP_STATUS | LM_LED2_ON_A)) &&
           (ctrl & LM_ENABLE_B) && s->regs[LM_BRIGHT_B] >= 4;
}

static void lm3630a_init(Object *obj)
{
    LM3630AState *s = LM3630A(obj);

    lm3630a_reset(s);
    qdev_init_gpio_in_named(DEVICE(obj), lm3630a_enable, "enable", 1);
    object_property_add_uint8_ptr(obj, "bank-a", &s->regs[LM_BRIGHT_A],
                                  OBJ_PROP_FLAG_READ);
    object_property_add_uint8_ptr(obj, "bank-b", &s->regs[LM_BRIGHT_B],
                                  OBJ_PROP_FLAG_READ);
}

static void lm3630a_class_init(ObjectClass *klass, const void *data)
{
    I2CSlaveClass *sc = I2C_SLAVE_CLASS(klass);

    sc->event = lm3630a_event;
    sc->recv = lm3630a_recv;
    sc->send = lm3630a_send;
    object_class_property_add_bool(klass, "bank-a-on", lm3630a_bank_a_on, NULL);
    object_class_property_add_bool(klass, "bank-b-on", lm3630a_bank_b_on, NULL);
}

static const TypeInfo lm3630a_info = {
    .name = TYPE_LM3630A,
    .parent = TYPE_I2C_SLAVE,
    .instance_size = sizeof(LM3630AState),
    .instance_init = lm3630a_init,
    .class_init = lm3630a_class_init,
};

static void lm3630a_register_types(void)
{
    type_register_static(&lm3630a_info);
}

type_init(lm3630a_register_types)
