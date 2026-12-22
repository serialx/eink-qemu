/*
 * TI BQ27220 fuel gauge on I2C (X3 and Sticky).
 *
 * Standard commands as 16-bit little-endian words at their byte addresses:
 * Temperature (0x06), Voltage (0x08, "voltage-mv"), Current (0x0C,
 * "current-ma", signed: positive = charging, which the X3 firmware takes as
 * USB power and goes back to sleep on at boot), RemainingCapacity (0x10),
 * FullChargeCapacity (0x12), StateOfCharge (0x2C, "soc"), OperationStatus
 * (0x3A: SEC in bits 2:1, CFGUPDATE bit 10), DesignCapacity (0x3C).
 * Control (0x00) takes the UNSEAL keys (0414 3672), FULL_ACCESS (FFFF FFFF),
 * ENTER_CFG_UPDATE (0090), EXIT_CFG_UPDATE[_REINIT] (0092/0091) and SEAL
 * (0030). The data-memory window MACControl (0x3E) / MACData (0x40) /
 * MACDataSum (0x60) handles control replies and the gas gauging profile
 * (TI SLUUBD4A). Profile bytes are RAM, including the
 * big-endian Learned FCC and Design Capacity. The sticky-profile property
 * initializes charge thresholds for an installed battery. Version numbers
 * are synthetic.
 * The X3 retains its original word-only protocol via legacy-word-access.
 * The "charging" input selects a fixed positive current while the board
 * charger is active. Otherwise current-ma describes the battery load.
 * Snooze is a flag only. No calibration, learning or battery simulation.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */
#include "qemu/osdep.h"
#include "qemu/module.h"
#include "qemu/bswap.h"
#include "hw/i2c/i2c.h"
#include "hw/core/qdev-properties.h"

#define TYPE_BQ27220 "bq27220"
OBJECT_DECLARE_SIMPLE_TYPE(BQ27220State, BQ27220)

#define R_CONTROL       0x00
#define R_TEMPERATURE   0x06
#define R_VOLTAGE       0x08
#define R_BAT_STATUS    0x0A
#define R_CURRENT       0x0C
#define R_REMAINING     0x10
#define R_FCC           0x12
#define R_AVG_CURRENT   0x14
#define R_SOC           0x2C
#define R_SOH           0x2E
#define R_OPSTATUS      0x3A
#define R_DESIGN_CAP    0x3C
#define R_MAC_CONTROL   0x3E
#define R_MAC_DATA      0x40
#define R_MAC_SUM       0x60
#define R_MAC_LEN       0x61

#define SEC_FULL        1
#define SEC_UNSEALED    2
#define SEC_SEALED      3
#define OPSTATUS_CFGUPDATE BIT(10)

#define OPSTATUS_INITCOMP BIT(5)
#define CONTROL_SNOOZE BIT(3)

#define DM_BASE            0x9000
#define DM_TAPER_CURRENT   0x9201
#define DM_FC_CLEAR_RSOC   0x928D
#define DM_LEARNED_FCC     0x929D
#define DM_DESIGN_CAP      0x929F
#define DM_CHARGE_TERM_V   0x92A5
#define DM_EDV0            0x92B4
#define DM_EDV1            0x92B7
#define DM_EDV2            0x92BA

struct BQ27220State {
    I2CSlave parent_obj;

    uint32_t voltage_mv;
    int32_t current_ma;
    bool charging;
    uint32_t soc;
    uint32_t design_cap;
    bool sticky_profile;
    uint8_t dm[0x400];
    uint16_t control_status;
    bool response_moved;
    uint8_t sec;
    bool cfgupdate;
    uint16_t last_key;
    uint16_t mac_addr;
    uint8_t regs[0x80];
    uint8_t ptr;
    bool sum_written;
    bool legacy;
    unsigned nwrite;
    uint16_t word;
};

static void bq27220_put16(BQ27220State *s, uint8_t reg, uint16_t v)
{
    s->regs[reg] = v;
    s->regs[reg + 1] = v >> 8;
}

static uint8_t bq27220_checksum(BQ27220State *s, unsigned len)
{
    uint8_t sum = 0;

    for (unsigned i = 0; i < len + 2; i++) {
        sum += s->regs[R_MAC_CONTROL + i];
    }
    return ~sum;
}

static void bq27220_reply(BQ27220State *s, uint16_t addr, unsigned len)
{
    s->mac_addr = addr;
    bq27220_put16(s, R_MAC_CONTROL, addr);
    s->regs[R_MAC_SUM] = bq27220_checksum(s, len);
    s->regs[R_MAC_LEN] = len + 4;
}

static void bq27220_mac_load(BQ27220State *s, uint16_t addr)
{
    unsigned offset = addr - DM_BASE;
    unsigned len = 0;

    memset(s->regs + R_MAC_DATA, 0, 32);
    if (offset < sizeof(s->dm) && s->sec != SEC_SEALED) {
        len = MIN(32, sizeof(s->dm) - offset);
        memcpy(s->regs + R_MAC_DATA, s->dm + offset, len);
    }
    bq27220_reply(s, addr, len);
}

static void bq27220_commit(BQ27220State *s, uint8_t length)
{
    unsigned len = length - 4;
    unsigned offset = s->mac_addr - DM_BASE;

    if (s->cfgupdate && s->sec != SEC_SEALED && len && len <= 32 &&
        offset <= sizeof(s->dm) - len &&
        s->regs[R_MAC_SUM] == bq27220_checksum(s, len)) {
        memcpy(s->dm + offset, s->regs + R_MAC_DATA, len);
    }
    bq27220_mac_load(s, s->mac_addr);
}

static void bq27220_refresh(BQ27220State *s)
{
    uint16_t fcc = lduw_be_p(s->dm + (DM_LEARNED_FCC - DM_BASE));
    uint16_t design = lduw_be_p(s->dm + (DM_DESIGN_CAP - DM_BASE));
    uint16_t status = s->sec << 1;
    int16_t current = s->charging ? 420 : s->current_ma;

    bq27220_put16(s, R_TEMPERATURE, 2982);     /* 25 C in 0.1 K */
    bq27220_put16(s, R_VOLTAGE, s->voltage_mv);
    bq27220_put16(s, R_CURRENT, current);
    bq27220_put16(s, R_FCC, fcc);
    bq27220_put16(s, R_REMAINING, fcc * MIN(s->soc, 100) / 100);
    bq27220_put16(s, R_SOC, s->soc);
    if (!s->legacy) {
        status |= OPSTATUS_INITCOMP;
        bq27220_put16(s, R_AVG_CURRENT, current);
        bq27220_put16(s, R_BAT_STATUS,
                      BIT(3) | (current < 0 ? BIT(0) : 0));
        bq27220_put16(s, R_SOH, design ? MIN(100, fcc * 100 / design) : 0);
    }
    if (s->cfgupdate) {
        status |= OPSTATUS_CFGUPDATE;
    }
    bq27220_put16(s, R_OPSTATUS, status);
    bq27220_put16(s, R_DESIGN_CAP, design);
}

static void bq27220_security(BQ27220State *s, uint16_t sub)
{
    switch (sub) {
    case 0x0030:    /* SEAL */
        if (!s->legacy) {
            s->cfgupdate = false;
        }
        s->sec = SEC_SEALED;
        break;
    case 0x0090:    /* ENTER_CFG_UPDATE */
        if (s->sec != SEC_SEALED) {
            s->cfgupdate = true;
        }
        break;
    case 0x0091:    /* EXIT_CFG_UPDATE_REINIT */
    case 0x0092:    /* EXIT_CFG_UPDATE */
        s->cfgupdate = false;
        break;
    case 0x3672:
        if (s->last_key == 0x0414 && s->sec == SEC_SEALED) {
            s->sec = SEC_UNSEALED;
        }
        break;
    case 0xFFFF:
        if (s->last_key == 0xFFFF && s->sec == SEC_UNSEALED) {
            s->sec = SEC_FULL;
        }
        break;
    }
    s->last_key = sub;
}

static void bq27220_control(BQ27220State *s, uint16_t sub)
{
    uint8_t *data = s->regs + R_MAC_DATA;
    unsigned len = 2;

    if (!sub) {
        return;
    }
    s->response_moved = sub == 1 || sub == 2;
    memset(data, 0, 32);
    switch (sub) {
    case 0x0001:    /* DEVICE_NUMBER */
        stw_le_p(data, 0x0220);
        break;
    case 0x0002:    /* FW_VERSION */
        stw_le_p(data, 0x0220);
        stw_le_p(data + 2, 0x0100);
        stw_le_p(data + 4, 1);
        len = 11;
        break;
    case 0x0003:    /* HW_VERSION */
        stw_le_p(data, 1);
        break;
    case 0x0013:    /* SET_SNOOZE */
        s->control_status |= CONTROL_SNOOZE;
        break;
    case 0x0014:    /* CLEAR_SNOOZE */
        s->control_status &= ~CONTROL_SNOOZE;
        break;
    default:
        break;
    }
    bq27220_security(s, sub);
    bq27220_reply(s, sub, len);
}

/* Preserve the X3 model's two-byte window and whole-word writes at STOP. */
static void bq27220_legacy_word(BQ27220State *s)
{
    uint8_t *data = s->regs + R_MAC_DATA;
    uint16_t addr = s->mac_addr;

    switch (s->ptr) {
    case R_CONTROL:
        bq27220_security(s, s->word);
        break;
    case R_MAC_CONTROL:
        addr = s->word;
        if (addr == DM_DESIGN_CAP || addr == DM_LEARNED_FCC) {
            memcpy(data, s->dm + (addr - DM_BASE), 2);
        } else {
            memset(data, 0, 2);
        }
        bq27220_reply(s, addr, 2);
        break;
    case R_MAC_DATA:
        stw_le_p(data, s->word);
        break;
    case R_MAC_SUM:
        if (s->cfgupdate && s->sec == SEC_FULL &&
            (addr == DM_DESIGN_CAP || addr == DM_LEARNED_FCC)) {
            memcpy(s->dm + (addr - DM_BASE), data, 2);
        }
        break;
    }
}

static int bq27220_event(I2CSlave *i2c, enum i2c_event event)
{
    BQ27220State *s = BQ27220(i2c);

    switch (event) {
    case I2C_START_SEND:
        s->nwrite = 0;
        s->sum_written = false;
        break;
    case I2C_START_RECV:
        bq27220_refresh(s);
        break;
    case I2C_FINISH:
        if (s->legacy && s->nwrite == 3) {
            bq27220_legacy_word(s);
        }
        break;
    default:
        break;
    }
    return 0;
}

static uint8_t bq27220_recv(I2CSlave *i2c)
{
    BQ27220State *s = BQ27220(i2c);
    uint8_t v = s->regs[s->ptr];

    if (s->ptr <= R_CONTROL + 1) {
        uint16_t status = s->response_moved ? 0xffa5 : s->control_status;

        v = status >> (8 * s->ptr);
        if (s->ptr == R_CONTROL + 1) {
            s->response_moved = false;
        }
    }
    s->ptr = (s->ptr + 1) % sizeof(s->regs);
    return v;
}

static int bq27220_send(I2CSlave *i2c, uint8_t data)
{
    BQ27220State *s = BQ27220(i2c);
    uint8_t reg;

    if (!s->nwrite++) {
        s->ptr = data % sizeof(s->regs);
        return 0;
    }
    if (s->legacy) {
        if (s->nwrite == 2) {
            s->word = data;
        } else if (s->nwrite == 3) {
            s->word |= data << 8;
        }
        return 0;
    }

    reg = s->ptr;
    s->ptr = (reg + 1) % sizeof(s->regs);
    if (reg <= R_CONTROL + 1 || (reg >= R_MAC_CONTROL && reg <= R_MAC_LEN)) {
        s->regs[reg] = data;
    }
    if (reg == R_CONTROL + 1 || reg == R_MAC_CONTROL + 1) {
        uint16_t word = lduw_le_p(s->regs + reg - 1);

        if (word < DM_BASE || word >= DM_BASE + sizeof(s->dm)) {
            bq27220_control(s, word);
        } else {
            bq27220_mac_load(s, word);
        }
    } else if (reg == R_MAC_SUM) {
        s->sum_written = true;
    } else if (reg == R_MAC_LEN && s->sum_written) {
        bq27220_commit(s, data);
    }
    return 0;
}

static void bq27220_reset_hold(Object *obj, ResetType type)
{
    BQ27220State *s = BQ27220(obj);

    s->sec = SEC_SEALED;
    s->cfgupdate = false;
    s->last_key = 0;
    s->control_status = 0;
    s->response_moved = false;
    s->ptr = 0;
    s->mac_addr = 0;
    memset(s->regs, 0, sizeof(s->regs));
    if (s->legacy) {
        memcpy(s->dm + (DM_LEARNED_FCC - DM_BASE),
               s->dm + (DM_DESIGN_CAP - DM_BASE), 2);
        bq27220_reply(s, 0, 2);
    }
    bq27220_refresh(s);
}

static void bq27220_charging(void *opaque, int n, int level)
{
    BQ27220State *s = opaque;

    s->charging = level;
}

static void bq27220_init(Object *obj)
{
    qdev_init_gpio_in_named(DEVICE(obj), bq27220_charging, "charging", 1);
}

static void bq27220_realize(DeviceState *dev, Error **errp)
{
    BQ27220State *s = BQ27220(dev);

    stw_be_p(s->dm + (DM_LEARNED_FCC - DM_BASE), s->design_cap);
    stw_be_p(s->dm + (DM_DESIGN_CAP - DM_BASE), s->design_cap);
    /* An in-use Sticky keeps the gauge powered across ESP32 resets. */
    if (s->sticky_profile) {
        stw_be_p(s->dm + (DM_TAPER_CURRENT - DM_BASE), 600);
        s->dm[DM_FC_CLEAR_RSOC - DM_BASE] = 99;
        stw_be_p(s->dm + (DM_CHARGE_TERM_V - DM_BASE), 100);
        stw_be_p(s->dm + (DM_EDV0 - DM_BASE), 2999);
        stw_be_p(s->dm + (DM_EDV1 - DM_BASE), 3340);
        stw_be_p(s->dm + (DM_EDV2 - DM_BASE), 3409);
    }
}

static const Property bq27220_properties[] = {
    DEFINE_PROP_BOOL("legacy-word-access", BQ27220State, legacy, false),
    DEFINE_PROP_BOOL("sticky-profile", BQ27220State, sticky_profile, false),
    DEFINE_PROP_UINT32("voltage-mv", BQ27220State, voltage_mv, 3900),
    DEFINE_PROP_INT32("current-ma", BQ27220State, current_ma, -80),
    DEFINE_PROP_UINT32("soc", BQ27220State, soc, 80),
    DEFINE_PROP_UINT32("design-cap-mah", BQ27220State, design_cap, 650),

};

static void bq27220_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    I2CSlaveClass *k = I2C_SLAVE_CLASS(klass);
    ResettableClass *rc = RESETTABLE_CLASS(klass);

    dc->realize = bq27220_realize;
    k->event = bq27220_event;
    k->recv = bq27220_recv;
    k->send = bq27220_send;
    rc->phases.hold = bq27220_reset_hold;
    device_class_set_props(dc, bq27220_properties);
}

static const TypeInfo bq27220_info = {
    .name = TYPE_BQ27220,
    .parent = TYPE_I2C_SLAVE,
    .instance_size = sizeof(BQ27220State),
    .instance_init = bq27220_init,
    .class_init = bq27220_class_init,
};

static void bq27220_register_types(void)
{
    type_register_static(&bq27220_info);
}

type_init(bq27220_register_types)
