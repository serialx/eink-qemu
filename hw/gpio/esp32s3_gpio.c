/*
 * ESP32-S3 GPIO emulation
 *
 * Models OUT/ENABLE (and W1TS/W1TC), IN, per-pin interrupt type/enable and
 * STATUS for GPIO0..48. Pins that are neither driven from outside ("pin-in"
 * lines) nor enabled as outputs read as 1, as if pulled up. Outputs are
 * reported on "pin-out" lines (1 while not enabled), and the levels of the
 * RTC pads GPIO0..21 on "rtc-pad" lines for the RTC controller's deep-sleep
 * wake. The matrix and IO_MUX route GPSPI clock, data and chip selects on
 * boards that register SPI pad groups. Unmodelled IO_MUX outputs float high.
 *
 * Copyright (c) 2023 Espressif Systems (Shanghai) Co. Ltd.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */

#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qapi/error.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/gpio/esp32s3_gpio.h"

#define R_OUT           0x04
#define R_OUT_W1TS      0x08
#define R_OUT_W1TC      0x0C
#define R_OUT1          0x10
#define R_OUT1_W1TS     0x14
#define R_OUT1_W1TC     0x18
#define R_ENABLE        0x20
#define R_ENABLE_W1TS   0x24
#define R_ENABLE_W1TC   0x28
#define R_ENABLE1       0x2C
#define R_ENABLE1_W1TS  0x30
#define R_ENABLE1_W1TC  0x34
#define R_STRAP         0x38
#define R_IN            0x3C
#define R_IN1           0x40
#define R_STATUS        0x44
#define R_STATUS_W1TS   0x48
#define R_STATUS_W1TC   0x4C
#define R_STATUS1       0x50
#define R_STATUS1_W1TS  0x54
#define R_STATUS1_W1TC  0x58
#define R_PCPU_INT      0x5C
#define R_PCPU_INT1     0x68
#define R_PIN0          0x74
#define R_PIN48         (R_PIN0 + 4 * 48)
#define R_STATUS_NEXT   0x14C
#define R_STATUS_NEXT1  0x150
#define R_IN_SEL        0x154
#define R_OUT_SEL       0x554
#define R_DATE          0x6FC

#define PIN_INT_TYPE(v) (((v) >> 7) & 0x7)
#define PIN_INT_ENA(v)  (((v) >> 13) & 0x1f)
#define PIN_WAKEUP_EN   BIT(10)

#define LO32(v) ((uint32_t)(v))
#define HI32(v) ((uint32_t)((v) >> 32))
#define PIN_MASK ((1ULL << ESP32S3_GPIO_COUNT) - 1)

void esp32s3_gpio_add_spi_bus(ESP32S3GPIOState *s, struct SSIBus *bus,
                              int clk, int mosi, int miso, uint64_t cs_pads)
{
    assert(s->num_spi < ARRAY_SIZE(s->spi));
    s->spi[s->num_spi++] = (Esp32s3SpiBus) {
        .bus = bus, .clk = clk, .mosi = mosi, .miso = miso,
        .cs_pads = cs_pads,
    };
}

/* IO_MUX table 6.12-1: function zero also selects GPIO on these pads. */
static bool gpio_matrix(ESP32S3GPIOState *s, int pin)
{
    int func = extract32(s->mux[pin], 12, 3);

    return func == 1 || (func == 0 && (pin <= 21 || (pin >= 33 && pin <= 38) ||
                                       pin == 45 || pin == 46));
}

/* Return the matrix signal number also for direct FSPI functions. */
static int gpio_signal(ESP32S3GPIOState *s, int pin)
{
    int func = extract32(s->mux[pin], 12, 3);
    static const int fspi[] = { 110, 103, 101, 102 };

    if (gpio_matrix(s, pin)) {
        return s->out_sel[pin] & 0x1ff;
    }
    if (func == 4 && pin >= 10 && pin <= 13) {
        return fspi[pin - 10];
    }
    if (func == 2 && pin >= 34 && pin <= 37) {
        return fspi[pin - 34];
    }
    return -1;
}

static bool gpio_spi_enabled(ESP32S3GPIOState *s, int pin)
{
    uint32_t sel = s->out_sel[pin];

    if (s->hold & BIT_ULL(pin)) {
        return false;
    }
    if (!gpio_matrix(s, pin)) {
        return true;
    }
    bool enable = !(sel & BIT(10)) || (s->enable & BIT_ULL(pin));

    return enable != !!(sel & BIT(11));
}

bool esp32s3_gpio_spi_output(ESP32S3GPIOState *s, int host, Esp32s3SpiBus *bus,
                             uint8_t *invert)
{
    int clk = host ? 66 : 101;

    *invert = gpio_matrix(s, bus->mosi) &&
              (s->out_sel[bus->mosi] & BIT(9)) ? 0xff : 0;
    return gpio_signal(s, bus->clk) == clk && gpio_spi_enabled(s, bus->clk) &&
           gpio_signal(s, bus->mosi) == clk + 2 &&
           gpio_spi_enabled(s, bus->mosi);
}

/* A constant source has no matching pad. Unconnected SPI inputs float high. */
int esp32s3_gpio_spi_input(ESP32S3GPIOState *s, int host, bool sio,
                           uint8_t *idle, uint8_t *invert)
{
    int signal = (host ? 67 : 102) + sio;
    uint32_t sel = s->in_sel[signal];

    *idle = 0xff;
    *invert = 0;
    if (sel & BIT(7)) {
        int pin = sel & 63;

        *invert = sel & BIT(6) ? 0xff : 0;
        *idle = (pin == 0x3c ? 0 : 0xff) ^ *invert;
        if (pin < ESP32S3_GPIO_COUNT && gpio_matrix(s, pin)) {
            return pin;
        }
    } else if (!host) {
        for (int pin = sio ? 11 : 13; pin <= 37; pin += 24) {
            if (!gpio_matrix(s, pin) &&
                gpio_signal(s, pin) == signal) {
                return pin;
            }
        }
    }
    return -1;
}

static uint64_t gpio_output(ESP32S3GPIOState *s)
{
    uint64_t out = (s->out_reg & s->enable) | ~s->enable;

    out = (out & ~s->cs_mask) | s->cs_out;
    return (out & ~s->hold) | (s->held_level & s->hold);
}

static uint64_t gpio_in(ESP32S3GPIOState *s)
{
    uint64_t level = gpio_output(s);

    /* The two high-numbered strapping pins have weak reset pulldowns. */
    if (s->num_spi) {
        for (int i = 45; i <= 46; i++) {
            if ((s->mux[i] & (BIT(7) | BIT(8))) == BIT(7) &&
                !((s->enable | s->cs_mask | s->hold) & BIT_ULL(i))) {
                level &= ~BIT_ULL(i);
            }
        }
    }
    return ((s->ext_level & s->ext_driven) |
            (level & ~s->ext_driven)) & PIN_MASK;
}

static uint64_t gpio_int_pins(ESP32S3GPIOState *s)
{
    uint64_t m = 0;
    for (int i = 0; i < ESP32S3_GPIO_COUNT; i++) {
        if (PIN_INT_ENA(s->pin[i]) && PIN_INT_TYPE(s->pin[i])) {
            m |= 1ULL << i;
        }
    }
    return m;
}

/* Latch edges/levels into STATUS and drive the interrupt line. */
static void gpio_update(ESP32S3GPIOState *s)
{
    uint64_t in = gpio_in(s);
    uint64_t rise = in & ~s->last_in, fall = ~in & s->last_in;

    for (int i = 0; i < ESP32S3_GPIO_COUNT; i++) {
        uint64_t b = 1ULL << i;
        switch (PIN_INT_TYPE(s->pin[i])) {
        case 1: if (rise & b) s->status |= b; break;
        case 2: if (fall & b) s->status |= b; break;
        case 3: if ((rise | fall) & b) s->status |= b; break;
        case 4: if (!(in & b)) s->status |= b; break;
        case 5: if (in & b) s->status |= b; break;
        }
    }
    s->last_in = in;

    /* A pin that isn't an output floats high (pull-up), so devices see it released. */
    uint64_t out = gpio_output(s);
    uint64_t changed = (out ^ s->last_out) & PIN_MASK;
    s->last_out = out;
    /* A deselect/reselect pulse can occur entirely between two SPI callbacks. */
    for (int i = 0; changed && i < s->num_spi; i++) {
        if (changed & s->spi[i].cs_pads) {
            s->spi[i].route_version++;
        }
    }
    for (int i = 0; changed; i++, changed >>= 1) {
        if (changed & 1) {
            qemu_set_irq(s->out[i], (out >> i) & 1);
        }
    }
    qemu_set_irq(s->irq, (s->status & gpio_int_pins(s)) != 0);

    uint32_t pads = in & ((1u << ESP32S3_GPIO_RTC_PAD_COUNT) - 1);
    uint32_t pads_changed = pads ^ s->last_pad;
    s->last_pad = pads;
    for (int i = 0; pads_changed; i++, pads_changed >>= 1) {
        if (pads_changed & 1) {
            qemu_set_irq(s->rtc_pad[i], (pads >> i) & 1);
        }
    }

    /* Light-sleep GPIO wakeup only supports level triggers (4 low, 5 high). */
    bool wake = false;
    for (int i = 0; i < ESP32S3_GPIO_COUNT && !wake; i++) {
        uint32_t t = PIN_INT_TYPE(s->pin[i]);
        bool level = (in >> i) & 1;
        wake = (s->pin[i] & PIN_WAKEUP_EN) && ((t == 4 && !level) || (t == 5 && level));
    }
    qemu_set_irq(s->wake, wake);
}

static void gpio_set_in(void *opaque, int n, int level)
{
    ESP32S3GPIOState *s = opaque;
    s->ext_driven |= 1ULL << n;
    s->ext_level = (s->ext_level & ~(1ULL << n)) | ((uint64_t)(level != 0) << n);
    gpio_update(s);
}

static void gpio_route_cs(ESP32S3GPIOState *s)
{
    s->cs_mask = s->cs_out = 0;
    for (int pin = 0; pin < ESP32S3_GPIO_COUNT; pin++) {
        int sig = gpio_signal(s, pin);
        bool high;

        if (sig >= 110 && sig <= 115) {
            high = s->cs_level[0] & BIT(sig - 110);
        } else if (sig == 71 || sig == 72 || sig == 127) {
            high = s->cs_level[1] & BIT(sig == 127 ? 2 : sig - 71);
        } else if (!gpio_matrix(s, pin)) {
            /* A direct function disconnects both matrix CS and GPIO_OUT. */
            high = true;
        } else {
            continue;
        }
        if (gpio_matrix(s, pin) && (s->out_sel[pin] & BIT(9))) {
            high = !high;
        }
        s->cs_mask |= BIT_ULL(pin);
        if (high || !gpio_spi_enabled(s, pin)) {
            s->cs_out |= BIT_ULL(pin);
        }
    }
    gpio_update(s);
}

void esp32s3_gpio_spi_cs(ESP32S3GPIOState *s, int host, uint8_t levels)
{
    if (s->cs_level[host] != levels) {
        s->cs_level[host] = levels;
        gpio_route_cs(s);
    }
}

static void gpio_spi_reconfigured(ESP32S3GPIOState *s, uint64_t changed)
{
    for (int i = 0; i < s->num_spi; i++) {
        Esp32s3SpiBus *pins = &s->spi[i];

        if (changed & (BIT_ULL(pins->clk) | BIT_ULL(pins->mosi))) {
            pins->route_version++;
        }
    }
}

static void gpio_set_hold(void *opaque, int pin, int level)
{
    ESP32S3GPIOState *s = opaque;
    uint64_t bit = BIT_ULL(pin);

    if (level) {
        s->held_level = (s->held_level & ~bit) | (gpio_output(s) & bit);
        s->hold |= bit;
    } else {
        s->hold &= ~bit;
    }
    gpio_spi_reconfigured(s, bit);
    gpio_route_cs(s);
}

static uint64_t mux_read(void *opaque, hwaddr addr, unsigned int size)
{
    ESP32S3GPIOState *s = opaque;

    return s->num_spi && addr >= 4 && addr < 4 + sizeof(s->mux) ? s->mux[addr / 4 - 1] : 0;
}

static void mux_write(void *opaque, hwaddr addr, uint64_t value, unsigned int size)
{
    ESP32S3GPIOState *s = opaque;

    if (s->num_spi && addr >= 4 && addr < 4 + sizeof(s->mux)) {
        int pin = addr / 4 - 1;

        if ((s->mux[pin] ^ value) & (7 << 12)) {
            gpio_spi_reconfigured(s, BIT_ULL(pin));
        }
        s->mux[pin] = value;
        gpio_route_cs(s);
    }
}

static const MemoryRegionOps mux_ops = {
    .read = mux_read,
    .write = mux_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static uint64_t gpio_read(void *opaque, hwaddr addr, unsigned int size)
{
    ESP32S3GPIOState *s = opaque;

    if (s->num_spi && addr >= R_OUT_SEL && addr < R_OUT_SEL + sizeof(s->out_sel)) {
        return s->out_sel[(addr - R_OUT_SEL) / 4];
    }
    if (s->num_spi && addr >= R_IN_SEL && addr < R_IN_SEL + sizeof(s->in_sel)) {
        return s->in_sel[(addr - R_IN_SEL) / 4];
    }
    if (addr >= R_PIN0 && addr <= R_PIN48) {
        return s->pin[(addr - R_PIN0) / 4];
    }
    switch (addr) {
    case R_OUT:            return LO32(s->out_reg);
    case R_OUT1:           return HI32(s->out_reg);
    case R_ENABLE:         return LO32(s->enable);
    case R_ENABLE1:        return HI32(s->enable);
    case R_STRAP:          return s->strap_mode;
    case R_IN:             return LO32(gpio_in(s));
    case R_IN1:            return HI32(gpio_in(s));
    case R_STATUS:         return LO32(s->status);
    case R_STATUS1:        return HI32(s->status);
    case R_PCPU_INT:       return LO32(s->status & gpio_int_pins(s));
    case R_PCPU_INT1:      return HI32(s->status & gpio_int_pins(s));
    case R_STATUS_NEXT:    return LO32(s->status);
    case R_STATUS_NEXT1:   return HI32(s->status);
    case R_DATE:           return 0x1907040;
    }
    return 0;
}

static void set_lo(uint64_t *r, uint32_t v) { *r = (*r & ~0xffffffffULL) | v; }
static void set_hi(uint64_t *r, uint32_t v) { *r = (*r & 0xffffffffULL) | ((uint64_t)v << 32); }

static void gpio_write(void *opaque, hwaddr addr, uint64_t value, unsigned int size)
{
    ESP32S3GPIOState *s = opaque;
    uint64_t v = (uint32_t)value;
    uint64_t old_enable = s->enable;

    if (s->num_spi && addr >= R_OUT_SEL && addr < R_OUT_SEL + sizeof(s->out_sel)) {
        int pin = (addr - R_OUT_SEL) / 4;

        if (s->out_sel[pin] != value) {
            gpio_spi_reconfigured(s, BIT_ULL(pin));
        }
        s->out_sel[pin] = value;
        gpio_route_cs(s);
        return;
    }
    if (s->num_spi && addr >= R_IN_SEL && addr < R_IN_SEL + sizeof(s->in_sel)) {
        s->in_sel[(addr - R_IN_SEL) / 4] = value;
        return;
    }
    if (addr >= R_PIN0 && addr <= R_PIN48) {
        s->pin[(addr - R_PIN0) / 4] = value;
        gpio_update(s);
        return;
    }
    switch (addr) {
    case R_OUT:           set_lo(&s->out_reg, v); break;
    case R_OUT_W1TS:      s->out_reg |= v; break;
    case R_OUT_W1TC:      s->out_reg &= ~v; break;
    case R_OUT1:          set_hi(&s->out_reg, v); break;
    case R_OUT1_W1TS:     s->out_reg |= v << 32; break;
    case R_OUT1_W1TC:     s->out_reg &= ~(v << 32); break;
    case R_ENABLE:        set_lo(&s->enable, v); break;
    case R_ENABLE_W1TS:   s->enable |= v; break;
    case R_ENABLE_W1TC:   s->enable &= ~v; break;
    case R_ENABLE1:       set_hi(&s->enable, v); break;
    case R_ENABLE1_W1TS:  s->enable |= v << 32; break;
    case R_ENABLE1_W1TC:  s->enable &= ~(v << 32); break;
    case R_STATUS:        set_lo(&s->status, v); break;
    case R_STATUS_W1TS:   s->status |= v; break;
    case R_STATUS_W1TC:   s->status &= ~v; break;
    case R_STATUS1:       set_hi(&s->status, v); break;
    case R_STATUS1_W1TS:  s->status |= v << 32; break;
    case R_STATUS1_W1TC:  s->status &= ~(v << 32); break;
    default:
        return;
    }
    if (s->num_spi && old_enable != s->enable) {
        uint64_t changed = (old_enable ^ s->enable) & PIN_MASK;

        while (changed) {
            int pin = ctz64(changed);

            if (gpio_matrix(s, pin) && (s->out_sel[pin] & BIT(10))) {
                gpio_spi_reconfigured(s, BIT_ULL(pin));
            }
            changed &= changed - 1;
        }
        gpio_route_cs(s);
    } else {
        gpio_update(s);
    }
}

static const MemoryRegionOps gpio_ops = {
    .read = gpio_read,
    .write = gpio_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static void esp32s3_gpio_reset_hold(Object *obj, ResetType type)
{
    ESP32S3GPIOState *s = ESP32S3_GPIO(obj);
    s->out_reg = s->enable = s->status = 0;
    s->cs_mask = s->cs_out = 0;
    memset(s->cs_level, 0xff, sizeof(s->cs_level));
    memset(s->in_sel, 0, sizeof(s->in_sel));
    for (int i = 0; i < ESP32S3_GPIO_COUNT; i++) {
        s->mux[i] = BIT(12);
        s->out_sel[i] = 256;
    }
    /* IO_MUX table 6.12-1: GPIO45 and GPIO46 reset to IE + WPD. */
    s->mux[45] = s->mux[46] = (2 << 10) | BIT(9) | BIT(7);
    memset(s->pin, 0, sizeof(s->pin));
    s->last_in = gpio_in(s);
}

static void esp32s3_gpio_reset_exit(Object *obj, ResetType type)
{
    ESP32S3GPIOState *s = ESP32S3_GPIO(obj);

    /*
     * Board wiring may be connected after the initial input callbacks have
     * cached released outputs. Publish every pull-up after all devices reset.
     */
    s->last_out = ~gpio_output(s);
    s->last_pad = ~(uint32_t)gpio_in(s);
    gpio_update(s);
}

static void esp32s3_gpio_init(Object *obj)
{
    ESP32S3GPIOState *s = ESP32S3_GPIO(obj);
    SysBusDevice *sbd = SYS_BUS_DEVICE(obj);

    memory_region_init_io(&s->iomem, obj, &gpio_ops, s, TYPE_ESP32S3_GPIO, 0x1000);
    sysbus_init_mmio(sbd, &s->iomem);
    memory_region_init_io(&s->iomux, obj, &mux_ops, s, "esp32s3.iomux", 0x2000);
    sysbus_init_mmio(sbd, &s->iomux);
    sysbus_init_irq(sbd, &s->irq);
    qdev_init_gpio_in_named(DEVICE(obj), gpio_set_hold, "hold", ESP32S3_GPIO_COUNT);
    qdev_init_gpio_in_named(DEVICE(obj), gpio_set_in, ESP32S3_GPIO_IN, ESP32S3_GPIO_COUNT);
    qdev_init_gpio_out_named(DEVICE(obj), s->out, ESP32S3_GPIO_OUT, ESP32S3_GPIO_COUNT);
    qdev_init_gpio_out_named(DEVICE(obj), &s->wake, ESP32S3_GPIO_WAKE, 1);
    qdev_init_gpio_out_named(DEVICE(obj), s->rtc_pad, ESP32S3_GPIO_RTC_PAD,
                             ESP32S3_GPIO_RTC_PAD_COUNT);
}

static const Property esp32s3_gpio_properties[] = {
    DEFINE_PROP_UINT32("strap_mode", ESP32S3GPIOState, strap_mode, ESP32S3_STRAP_MODE_FLASH_BOOT),
};

static void esp32s3_gpio_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    ResettableClass *rc = RESETTABLE_CLASS(klass);

    rc->phases.hold = esp32s3_gpio_reset_hold;
    rc->phases.exit = esp32s3_gpio_reset_exit;
    device_class_set_props(dc, esp32s3_gpio_properties);
}

static const TypeInfo esp32s3_gpio_info = {
    .name = TYPE_ESP32S3_GPIO,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(ESP32S3GPIOState),
    .instance_init = esp32s3_gpio_init,
    .class_init = esp32s3_gpio_class_init,
};

static void esp32s3_gpio_register_types(void)
{
    type_register_static(&esp32s3_gpio_info);
}

type_init(esp32s3_gpio_register_types)
