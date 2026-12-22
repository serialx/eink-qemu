/*
 * ESP32-S3 Bluetooth controller register interface.
 *
 * Models exchange-memory configuration and the sampled Bluetooth clock.
 * The optional low-power path completes wake and unconnected events.
 * RF packet transmission and reception are not implemented.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "system/address-spaces.h"

#define TYPE_ESP32S3_BLE "misc.esp32s3.ble"
OBJECT_DECLARE_SIMPLE_TYPE(Esp32s3BleState, ESP32S3_BLE)

#define REG_SIZE 0x1000
#define R_CONTROL 0x00
#define R_VERSION 0x04
#define R_MASK 0x0c
#define R_STATUS 0x10
#define R_RAW 0x14
#define R_ACK 0x18
#define R_BASETIMECNT 0x1c
#define R_FINETIMECNT 0x20
#define R_TARGET 0xec
#define R_FINE_TARGET 0xf0
#define R_START 0x100
#define R_WINDOW0 0x204
#define R_WINDOW_ENABLE 0x2c4
#define R_IRQ_FIFO 0x2d8
#define FIFO_POP BIT(0)
#define FIFO_CLEAR BIT(31)
#define INT_SLOT BIT(0)
#define INT_SLEEP BIT(3)
#define INT_END BIT(5)
#define INT_TIMER BIT(11)
#define LP_SLEEP BIT(0)
#define LP_RESTORE BIT(3)
#define LP_WAKE BIT(4)
#define LP_SLEEPING BIT(15)
#define LP_DURATION 0x04
#define LP_ELAPSED 0x08
#define SAMPLE_CLOCK BIT(31)
#define SOFT_RESET BIT(31)

typedef struct BleExchange {
    hwaddr addr;
    int64_t end_ns;
    uint8_t record[16];
} BleExchange;

struct Esp32s3BleState {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    uint32_t regs[REG_SIZE / 4];
    bool low_power;
    uint32_t queued;
    MemoryRegion lp_mem;
    uint32_t lp[REG_SIZE / 4];
    qemu_irq irq;
    int64_t sleep_start;
    QEMUTimer sleep_timer;
    QEMUTimer slot_timer;
    bool restoring;
    QEMUTimer target_timer;
    QEMUTimer event_timer;
    BleExchange events[16];
};

static void ble_next_slot(Esp32s3BleState *s)
{
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

    timer_mod(&s->slot_timer, now + 625000 - now % 625000);
}

static void ble_update_irq(Esp32s3BleState *s)
{
    uint32_t pending = s->regs[R_RAW / 4] & s->regs[R_MASK / 4];

    /*
     * Slot boundaries recur while the clock is being restored. The ROM
     * clears RAW before unmasking SLOT and can miss the first boundary.
     * Skip masked ticks until the guest needs the next one. An already
     * latched SLOT completes the handshake immediately on unmask.
     */
    if (s->restoring && (s->regs[R_MASK / 4] & INT_SLOT)) {
        if (pending & INT_SLOT) {
            s->restoring = false;
        } else if (!timer_pending(&s->slot_timer)) {
            ble_next_slot(s);
        }
    }

    /* One bounded record holds the newly asserted sources until popped. */
    s->queued |= pending & ~s->regs[R_STATUS / 4];
    s->regs[R_STATUS / 4] = pending;
    qemu_set_irq(s->irq, s->regs[R_STATUS / 4] != 0);
}

static void ble_target(void *opaque)
{
    Esp32s3BleState *s = opaque;

    s->regs[R_RAW / 4] |= INT_TIMER;
    ble_update_irq(s);
}

static int64_t ble_deadline(uint32_t coarse, uint32_t fine)
{
    const int64_t period = (1LL << 28) * 625;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    int64_t target = (coarse & 0x0fffffff) * 625LL +
                     624 - MIN(624U, fine);
    int64_t delta = target - (now / 500) % period;

    /* Interpret the wrapped half-slot clock within half of its range. */
    if (delta < -period / 2) {
        delta += period;
    } else if (delta > period / 2) {
        delta -= period;
    }
    return delta > 0 ? now - now % 500 + delta * 500 : now + 500;
}

static void ble_arm_target(Esp32s3BleState *s)
{
    timer_mod(&s->target_timer, ble_deadline(s->regs[R_TARGET / 4],
                                             s->regs[R_FINE_TARGET / 4]));
}

/* S3 exchange table: 16 entries at EM offset zero, in window 0. */
static hwaddr ble_et_addr(Esp32s3BleState *s, unsigned index)
{
    /* Only the internal DRAM portion of the 18-bit word address is valid. */
    uint32_t map = s->regs[R_WINDOW0 / 4];
    hwaddr base = 0x3fc00000 + (map & 0x3ffff) * 4;

    if (!(s->regs[R_WINDOW_ENABLE / 4] & 1) || (map >> 18) ||
        base < 0x3fc88000 || base > 0x3fd00000 - 16 * 16) {
        return 0;
    }
    return base + 16 * index;
}

static void ble_complete(Esp32s3BleState *s, unsigned index)
{
    BleExchange *event = &s->events[index];
    hwaddr addr = ble_et_addr(s, index);
    uint8_t record[16];

    /* A reprogrammed or unmapped entry no longer belongs to this event. */
    if (addr && addr == event->addr &&
        address_space_read(&address_space_memory, addr, MEMTXATTRS_UNSPECIFIED,
                           record, sizeof(record)) == MEMTX_OK &&
        !memcmp(record, event->record, sizeof(record))) {
        /* No peer responded: mark done and signal EOF, with no RX data. */
        record[0] |= 3 << 3;
        if (address_space_write(&address_space_memory, addr,
                                MEMTXATTRS_UNSPECIFIED, record,
                                1) == MEMTX_OK) {
            s->regs[R_RAW / 4] |= INT_END;
            ble_update_irq(s);
        }
    }
}

static void ble_end(void *opaque)
{
    Esp32s3BleState *s = opaque;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

    for (unsigned i = 0; i < ARRAY_SIZE(s->events); i++) {
        BleExchange *event = &s->events[i];

        if (event->addr) {
            if (event->end_ns <= now) {
                ble_complete(s, i);
                event->addr = 0;
            } else {
                timer_mod_anticipate_ns(&s->event_timer, event->end_ns);
            }
        }
    }
}

static void ble_start(Esp32s3BleState *s, unsigned index)
{
    BleExchange *event = &s->events[index];
    hwaddr addr = ble_et_addr(s, index);
    int64_t start;
    uint16_t duration;

    if (!addr || event->addr ||
        address_space_read(&address_space_memory, addr, MEMTXATTRS_UNSPECIFIED,
                           event->record, sizeof(event->record)) != MEMTX_OK ||
        (event->record[0] & 0x38)) {
        return;
    }
    event->addr = addr;
    start = ble_deadline(ldl_le_p(event->record + 2),
                         lduw_le_p(event->record + 6));
    /* ROM r_sch_prog_push encodes microseconds or 312.5 us half-slots. */
    duration = lduw_le_p(event->record + 10);
    event->end_ns = start + (duration & 0x7fff) *
                    ((duration & BIT(15)) ? 312500LL : 1000LL);
    timer_mod_anticipate_ns(&s->event_timer, event->end_ns);
}

static uint32_t ble_elapsed(Esp32s3BleState *s)
{
    /* The S3 uses the 40 MHz crystal divided by 40 while the radio sleeps. */
    return (qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) - s->sleep_start) / 1000;
}

static void ble_wakeup(void *opaque)
{
    Esp32s3BleState *s = opaque;

    s->lp[LP_ELAPSED / 4] = ble_elapsed(s);
    s->lp[0] &= ~(LP_SLEEPING | LP_SLEEP);
    s->regs[R_RAW / 4] |= INT_SLEEP;
    ble_update_irq(s);
}

static void ble_slot(void *opaque)
{
    Esp32s3BleState *s = opaque;

    s->regs[R_RAW / 4] |= INT_SLOT;
    ble_update_irq(s);
}

static uint64_t lp_read(void *opaque, hwaddr addr, unsigned size)
{
    Esp32s3BleState *s = opaque;

    if (addr == LP_ELAPSED && (s->lp[0] & LP_SLEEPING)) {
        return ble_elapsed(s);
    }
    return s->lp[addr / 4];
}

static void lp_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    Esp32s3BleState *s = opaque;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    bool sleeping = s->lp[0] & LP_SLEEPING;

    if (addr != 0) {
        if (addr != LP_ELAPSED) {
            s->lp[addr / 4] = value;
        }
        return;
    }
    s->lp[0] = value & ~(LP_SLEEPING | LP_WAKE | LP_RESTORE);
    if (sleeping && (value & LP_WAKE)) {
        timer_del(&s->sleep_timer);
        ble_wakeup(s);
    } else if (value & LP_RESTORE) {
        timer_del(&s->sleep_timer);
        s->lp[0] &= ~LP_SLEEP;
        s->restoring = true;
        ble_next_slot(s);
    } else if (value & LP_SLEEP) {
        s->lp[0] |= LP_SLEEPING;
        if (!sleeping) {
            s->sleep_start = now;
            timer_mod(&s->sleep_timer, now +
                      MAX(1U, s->lp[LP_DURATION / 4]) * 1000LL);
        }
    } else {
        timer_del(&s->sleep_timer);
    }
}

static const MemoryRegionOps lp_ops = {
    .read = lp_read,
    .write = lp_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static uint64_t ble_read(void *opaque, hwaddr addr, unsigned size)
{
    Esp32s3BleState *s = opaque;

    if (addr == R_IRQ_FIFO && s->low_power) {
        /* Count in bits 9:5, pending sources in bits 30:10. */
        return s->regs[addr / 4] | (s->queued ? BIT(5) : 0) |
               (s->queued << 10);
    }
    if (addr == R_VERSION) {
        return 0x09001b00;
    }
    return s->regs[addr / 4];
}

/* The controller's software reset preserves the register configuration. */
static void ble_cancel(Esp32s3BleState *s)
{
    s->regs[R_RAW / 4] = 0;
    s->queued = 0;
    memset(s->events, 0, sizeof(s->events));
    memset(s->lp, 0, sizeof(s->lp));
    timer_del(&s->sleep_timer);
    timer_del(&s->slot_timer);
    s->restoring = false;
    timer_del(&s->event_timer);
    timer_del(&s->target_timer);
    ble_update_irq(s);
}

static void ble_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    Esp32s3BleState *s = opaque;

    if (addr == R_VERSION) {
        return;
    }
    if (s->low_power) {
        switch (addr) {
        case R_IRQ_FIFO:
            if (value & (FIFO_POP | FIFO_CLEAR)) {
                s->queued = 0;
            }
            s->regs[addr / 4] = value & 0x1e;
            return;
        case R_START:
            if (value & BIT(31)) {
                ble_start(s, value & 15);
            }
            return;
        case R_FINE_TARGET:
            s->regs[addr / 4] = value & 0x3ff;
            if (s->regs[R_MASK / 4] & INT_TIMER) {
                ble_arm_target(s);
            }
            return;
        case R_MASK:
            if ((value ^ s->regs[addr / 4]) & INT_TIMER) {
                if (value & INT_TIMER) {
                    ble_arm_target(s);
                } else {
                    timer_del(&s->target_timer);
                }
            }
            s->regs[addr / 4] = value;
            ble_update_irq(s);
            return;
        case R_STATUS:
        case R_RAW:
            return;
        case R_ACK:
            s->regs[R_RAW / 4] &= ~value;
            ble_update_irq(s);
            return;
        }
    }
    if (addr == R_CONTROL) {
        if (s->low_power && (value & SOFT_RESET)) {
            ble_cancel(s);
        }
        s->regs[addr / 4] = value & ~SOFT_RESET;
    } else if (addr == R_BASETIMECNT && (value & SAMPLE_CLOCK)) {
        /* Half-slot count and a descending half-microsecond fine counter. */
        uint64_t ticks = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) / 500;
        s->regs[R_BASETIMECNT / 4] = (ticks / 625) & 0x0fffffff;
        s->regs[R_FINETIMECNT / 4] = 624 - ticks % 625;
    } else {
        s->regs[addr / 4] = value;
    }
}

static const MemoryRegionOps ble_ops = {
    .read = ble_read,
    .write = ble_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void ble_reset(DeviceState *dev)
{
    Esp32s3BleState *s = ESP32S3_BLE(dev);

    memset(s->regs, 0, sizeof(s->regs));
    if (s->low_power) {
        ble_cancel(s);
    }
}

static void ble_init(Object *obj)
{
    Esp32s3BleState *s = ESP32S3_BLE(obj);

    memory_region_init_io(&s->iomem, obj, &ble_ops, s, TYPE_ESP32S3_BLE, REG_SIZE);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
    memory_region_init_io(&s->lp_mem, obj, &lp_ops, s, "ble-lp", REG_SIZE);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->lp_mem);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
    timer_init_ns(&s->sleep_timer, QEMU_CLOCK_VIRTUAL, ble_wakeup, s);
    timer_init_ns(&s->target_timer, QEMU_CLOCK_VIRTUAL, ble_target, s);
    timer_init_ns(&s->event_timer, QEMU_CLOCK_VIRTUAL, ble_end, s);
    timer_init_ns(&s->slot_timer, QEMU_CLOCK_VIRTUAL, ble_slot, s);
}

static const Property ble_properties[] = {
    DEFINE_PROP_BOOL("low-power", Esp32s3BleState, low_power, false),
};

static void ble_finalize(Object *obj)
{
    Esp32s3BleState *s = ESP32S3_BLE(obj);

    timer_del(&s->sleep_timer);
    timer_del(&s->slot_timer);
    timer_del(&s->event_timer);
    timer_del(&s->target_timer);
    timer_deinit(&s->sleep_timer);
    timer_deinit(&s->slot_timer);
    timer_deinit(&s->event_timer);
    timer_deinit(&s->target_timer);
}

static void ble_class_init(ObjectClass *klass, const void *data)
{
    device_class_set_props(DEVICE_CLASS(klass), ble_properties);
    device_class_set_legacy_reset(DEVICE_CLASS(klass), ble_reset);
}

static const TypeInfo ble_info = {
    .name = TYPE_ESP32S3_BLE,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Esp32s3BleState),
    .instance_init = ble_init,
    .instance_finalize = ble_finalize,
    .class_init = ble_class_init,
};

static void ble_register_types(void)
{
    type_register_static(&ble_info);
}

type_init(ble_register_types)
