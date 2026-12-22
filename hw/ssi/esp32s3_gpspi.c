/*
 * ESP32-S3 general-purpose SPI master (SPI2/SPI3), PIO and GDMA transfers.
 *
 * Setting CMD.USR shifts MS_DLEN+1 bits out of W0..W15 (byte 0 = W0 bits 7:0)
 * onto the SSI bus at the end of its SPI_CLOCK wire time, stores what comes
 * back in the same buffer, then clears USR and raises TRANS_DONE. A virtual
 * timer adds transaction-overhead-us, transaction-overhead-ns and an optional
 * number of transaction-overhead-clocks at the programmed SPI frequency. Transfers
 * longer than one byte also add buffer-overhead-ns for the buffered PIO path.
 * These effective setup costs default to zero; boards can calibrate them with
 * the guest driver's existing instruction time included in the measurement.
 * CMD.UPDATE self-clears. Routed boards support hardware CS,
 * command/address/dummy and full or half duplex, single-lane, MSB first.
 * SSI exchanges whole bytes at completion. A remapped bus loses the partial
 * transaction. Sub-byte framing, CS edge timing,
 * slave mode, DDR, segmented transfers and multi-lane modes are omitted.
 * Legacy boards retain their fixed bus and data-only timing.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */
#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/main-loop.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/ssi/ssi.h"
#include "hw/dma/esp_gdma.h"
#include "hw/gpio/esp32s3_gpio.h"
#include "trace.h"

#define TYPE_ESP32S3_GPSPI "ssi.esp32s3.gpspi"
OBJECT_DECLARE_SIMPLE_TYPE(Esp32s3GpspiState, ESP32S3_GPSPI)

#define R_CMD           0x00
#define R_ADDR          0x04
#define R_CLOCK         0x0C
#define R_USER          0x10
#define R_USER1         0x14
#define R_USER2         0x18
#define R_MISC          0x20
#define R_MS_DLEN       0x1C
#define R_DMA_CONF      0x30
#define R_DMA_INT_ENA   0x34
#define R_DMA_INT_CLR   0x38
#define R_DMA_INT_RAW   0x3C
#define R_DMA_INT_ST    0x40
#define R_DMA_INT_SET   0x44
#define R_W0            0x98
#define R_W15           0xD4
#define R_DATE          0xF0
#define REGS_SIZE       0x100

#define CMD_UPDATE      BIT(23)
#define CMD_USR         BIT(24)
#define INT_TRANS_DONE  BIT(12)
#define DMA_TX_ENA      BIT(28)
#define DMA_RX_ENA      BIT(27)
#define CK_DIS          BIT(6)
#define CS_KEEP_ACTIVE  BIT(30)
#define USER_COMMAND    BIT(31)
#define USER_ADDR       BIT(30)
#define USER_DUMMY      BIT(29)
#define USER_MOSI_HIGH  BIT(25)
#define USER_MISO_HIGH  BIT(24)
#define USER_SIO        BIT(17)
#define USER_DOUTDIN    BIT(0)
#define USER_MOSI       BIT(27)
#define USER_MISO       BIT(28)
#define MAX_TRANSFER_BYTES (1 << 15)

struct Esp32s3GpspiState {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    qemu_irq irq;
    SSIBus *bus;
    ESPGdmaState *gdma;
    ESP32S3GPIOState *gpio;
    bool spi3;
    bool cs_active;
    bool gated;
    bool in_reset;
    int64_t remaining_ns;
    uint32_t route_version[2];
    uint32_t selected[2];
    uint32_t regs[REGS_SIZE / 4];
    uint32_t int_raw;
    uint32_t int_ena;
    QEMUTimer *transfer_timer;
    uint32_t transaction_overhead_us;
    uint32_t transaction_overhead_ns;
    uint32_t transaction_overhead_clocks;
    uint32_t buffer_overhead_ns;
    bool zero_wire_time;
    uint32_t transfer_bytes;
    uint8_t rx_buf[MAX_TRANSFER_BYTES];
    uint8_t transfer_buf[MAX_TRANSFER_BYTES];
};

static void gpspi_update_irq(Esp32s3GpspiState *s)
{
    qemu_set_irq(s->irq, (s->int_raw & s->int_ena) != 0);
}

static bool gpspi_routed(Esp32s3GpspiState *s)
{
    return s->gpio && s->gpio->num_spi;
}

static void gpspi_cs(Esp32s3GpspiState *s, bool active)
{
    uint32_t misc = s->regs[R_MISC / 4];
    uint8_t level = (active ? misc : 0x3f) ^ extract32(misc, 7, 6);

    s->cs_active = active;
    esp32s3_gpio_spi_cs(s->gpio, s->spi3, level & 0x3f);
}

static bool gpspi_half_duplex(uint32_t user)
{
    return (user & USER_MOSI) && (user & USER_MISO) && !(user & USER_DOUTDIN);
}

/* SSI returns zero on an idle bus. The board pulls floating MISO high. */
static uint32_t gpspi_selected(SSIBus *bus)
{
    uint32_t selected = 0;
    BusChild *child;

    QTAILQ_FOREACH(child, &BUS(bus)->children, sibling) {
        SSIPeripheral *p = SSI_PERIPHERAL(child->child);
        SSICSMode polarity = p->spc->cs_polarity;

        if (polarity == SSI_CS_NONE || p->cs == (polarity == SSI_CS_HIGH)) {
            selected |= BIT(p->cs_index % 32);
        }
    }
    return selected;
}

static void gpspi_shift(Esp32s3GpspiState *s)
{
    uint32_t user = s->regs[R_USER / 4];
    uint32_t u1 = s->regs[R_USER1 / 4];
    uint32_t u2 = s->regs[R_USER2 / 4];
    uint32_t addr = s->regs[R_ADDR / 4];
    bool sio = (user & USER_SIO) && !(user & USER_DOUTDIN);
    uint8_t *rx = s->rx_buf;
    uint8_t idle, in_xor;
    int source = esp32s3_gpio_spi_input(s->gpio, s->spi3, sio, &idle, &in_xor);

    memset(rx, idle, s->transfer_bytes);

    for (int n = 0; n < s->gpio->num_spi; n++) {
        Esp32s3SpiBus *pins = &s->gpio->spi[n];
        SSIBus *bus = pins->bus;

        uint8_t out_xor;

        if (s->route_version[n] != pins->route_version ||
            !s->selected[n] || s->selected[n] != gpspi_selected(bus) ||
            !esp32s3_gpio_spi_output(s->gpio, s->spi3, pins, &out_xor)) {
            continue;
        }
        if (user & USER_COMMAND) {
            for (int b = 0; b <= (u2 >> 28); b += 8) {
                ssi_transfer(bus, ((u2 >> b) & 0xff) ^ out_xor);
            }
        }
        if (user & USER_ADDR) {
            for (int b = 0; b <= (u1 >> 27); b += 8) {
                ssi_transfer(bus, ((addr >> (24 - b)) & 0xff) ^ out_xor);
            }
        }
        if (user & USER_DUMMY) {
            for (int b = 0; b < ((u1 & 255) + 1) / 8; b++) {
                ssi_transfer(bus, 0xff ^ out_xor);
            }
        }
        if (gpspi_half_duplex(user)) {
            for (int i = 0; i < s->transfer_bytes; i++) {
                ssi_transfer(bus, s->transfer_buf[i] ^ out_xor);
            }
        }
        bool input = source >= 0 && source == (sio ? pins->mosi : pins->miso);
        bool tx = (user & USER_MOSI) && !gpspi_half_duplex(user);

        for (int i = 0; i < s->transfer_bytes; i++) {
            uint8_t byte = tx ? s->transfer_buf[i] : 0xff;
            uint8_t data = ssi_transfer(bus, byte ^ out_xor);

            if (input) {
                rx[i] = data ^ in_xor;
            }
        }
    }
    memcpy(s->transfer_buf, rx, s->transfer_bytes);
    gpspi_cs(s, s->regs[R_MISC / 4] & CS_KEEP_ACTIVE);
}

/* TRM 30.5.5.1: CPU transfers wrap within the selected W register window. */
static void gpspi_pio(Esp32s3GpspiState *s, bool receive)
{
    uint32_t high = receive ? USER_MISO_HIGH : USER_MOSI_HIGH;
    bool upper = (s->regs[R_USER / 4] & high) != 0;
    unsigned window = upper ? 32 : 64;
    uint8_t *w = (uint8_t *)&s->regs[R_W0 / 4 + (upper ? 8 : 0)];

    for (unsigned i = 0; i < s->transfer_bytes; i += window) {
        unsigned len = MIN(s->transfer_bytes - i, window);

        if (receive) {
            memcpy(w, s->transfer_buf + i, len);
        } else {
            memcpy(s->transfer_buf + i, w, len);
        }
    }
}

static void gpspi_transfer(void *opaque)
{
    Esp32s3GpspiState *s = opaque;
    uint8_t *buf = (uint8_t *)&s->regs[R_W0 / 4];
    uint32_t dma_conf = s->regs[R_DMA_CONF / 4];
    uint32_t chan;
    int periph = s->spi3 ? GDMA_SPI3 : GDMA_SPI2;

    /* DMA channels can remain enabled between half-duplex transactions.
     * Only the active data phase may consume a descriptor or touch its buffer.
     */
    if ((dma_conf & DMA_TX_ENA) && (s->regs[R_USER / 4] & USER_MOSI)) {
        if (!s->gdma ||
            !esp_gdma_get_channel_periph(s->gdma, periph,
                                         ESP_GDMA_OUT_IDX, &chan) ||
            !esp_gdma_read_channel(s->gdma, chan, s->transfer_buf,
                                   s->transfer_bytes)) {
            qemu_log_mask(LOG_GUEST_ERROR, "esp32s3_gpspi: TX DMA failed\n");
            memset(s->transfer_buf, 0xff, s->transfer_bytes);
        }
    }

    if (gpspi_routed(s)) {
        gpspi_shift(s);
    } else {
        for (uint32_t i = 0; i < s->transfer_bytes; i++) {
            s->transfer_buf[i] = ssi_transfer(s->bus, s->transfer_buf[i]);
        }
    }
    if ((dma_conf & DMA_RX_ENA) && (s->regs[R_USER / 4] & USER_MISO)) {
        if (!s->gdma ||
            !esp_gdma_get_channel_periph(s->gdma, periph,
                                         ESP_GDMA_IN_IDX, &chan) ||
            !esp_gdma_write_channel(s->gdma, chan, s->transfer_buf,
                                    s->transfer_bytes)) {
            qemu_log_mask(LOG_GUEST_ERROR, "esp32s3_gpspi: RX DMA failed\n");
        }
    } else if (!gpspi_routed(s)) {
        memcpy(buf, s->transfer_buf, MIN(s->transfer_bytes, 64));
    } else if (s->regs[R_USER / 4] & USER_MISO) {
        gpspi_pio(s, true);
    }
    qatomic_and(&s->regs[R_CMD / 4], ~(uint32_t)CMD_USR);
    s->int_raw |= INT_TRANS_DONE;
    gpspi_update_irq(s);
}

static void gpspi_start_transfer(Esp32s3GpspiState *s)
{
    uint32_t clock = s->regs[R_CLOCK / 4];
    uint32_t divider = (clock & BIT(31)) ? 1 :
        (((clock >> 18) & 0xf) + 1) * (((clock >> 12) & 0x3f) + 1);
    bool dma = s->regs[R_DMA_CONF / 4] & (DMA_TX_ENA | DMA_RX_ENA);
    uint32_t bits = (s->regs[R_MS_DLEN / 4] & 0x3ffff) + 1;

    if (!dma && !gpspi_routed(s)) {
        bits = MIN(bits, 512);
    }
    uint32_t data_bits = bits;
    if (gpspi_routed(s)) {
        uint32_t user = s->regs[R_USER / 4];
        uint32_t u1 = s->regs[R_USER1 / 4];

        if (!(user & (USER_MOSI | USER_MISO))) {
            data_bits = bits = 0;
        }
        if (gpspi_half_duplex(user)) {
            bits *= 2;
        }
        if (user & USER_COMMAND) {
            bits += (s->regs[R_USER2 / 4] >> 28) + 1;
        }
        if (user & USER_ADDR) {
            bits += (u1 >> 27) + 1;
        }
        if (user & USER_DUMMY) {
            bits += (u1 & 255) + 1;
        }
        if (user & BIT(7)) {
            bits += extract32(u1, 17, 5) + 1;
        }
        if (user & BIT(6)) {
            bits += extract32(u1, 22, 5) + 1;
        }
        gpspi_cs(s, true);
        for (int n = 0; n < s->gpio->num_spi; n++) {
            Esp32s3SpiBus *pins = &s->gpio->spi[n];

            s->route_version[n] = pins->route_version;
            s->selected[n] = (s->regs[R_MISC / 4] & CK_DIS) ? 0 :
                             gpspi_selected(pins->bus);
        }
    }
    /* clkcnt_h/l set the duty cycle; clkcnt_n sets the complete period. */
    int64_t duration_ns = DIV_ROUND_UP(((uint64_t)bits + s->transaction_overhead_clocks) * divider *
                                      NANOSECONDS_PER_SECOND, 80000000) +
                          (uint64_t)s->transaction_overhead_us * 1000;

    s->transfer_bytes = DIV_ROUND_UP(data_bits, 8);
    duration_ns += s->transaction_overhead_ns;
    if (s->transfer_bytes > 1) {
        duration_ns += s->buffer_overhead_ns;
    }
    memset(s->transfer_buf, 0, s->transfer_bytes);
    if (!gpspi_routed(s)) {
        memcpy(s->transfer_buf, &s->regs[R_W0 / 4], MIN(s->transfer_bytes, 64));
    } else if (!(s->regs[R_DMA_CONF / 4] & DMA_TX_ENA)) {
        gpspi_pio(s, false);
    }
    if (s->zero_wire_time) {
        /* Explicit non-accurate mode: avoid a timer for each SPI transfer. */
        trace_esp32s3_gpspi_transfer(80000000 / divider, s->transfer_bytes, 0);
        gpspi_transfer(s);
        return;
    }
    trace_esp32s3_gpspi_transfer(80000000 / divider, s->transfer_bytes,
                               duration_ns);
    timer_mod(s->transfer_timer,
              qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + duration_ns);
}

static uint64_t gpspi_read(void *opaque, hwaddr addr, unsigned int size)
{
    Esp32s3GpspiState *s = opaque;

    /* CMD polling needs only the register value, not the device's BQL. */
    if (addr == R_CMD) {
        return qatomic_read(&s->regs[R_CMD / 4]);
    }

    BQL_LOCK_GUARD();
    switch (addr) {
    case R_DMA_INT_RAW: return s->int_raw;
    case R_DMA_INT_ST:  return s->int_raw & s->int_ena;
    case R_DMA_INT_ENA: return s->int_ena;
    case R_DATE:        return 0x2101190;
    }
    return s->regs[addr / 4];
}

static void gpspi_write(void *opaque, hwaddr addr, uint64_t value, unsigned int size)
{
    Esp32s3GpspiState *s = opaque;

    BQL_LOCK_GUARD();
    if (s->in_reset || s->gated) {
        return;
    }
    switch (addr) {
    case R_CMD:
        if (qatomic_read(&s->regs[R_CMD / 4]) & CMD_USR) {
            if (value & CMD_USR) {
                qemu_log_mask(LOG_GUEST_ERROR,
                              "esp32s3_gpspi: USR while transfer pending\n");
            }
            break;
        }
        qatomic_set(&s->regs[R_CMD / 4], value & ~CMD_UPDATE);
        if (value & CMD_USR) {
            gpspi_start_transfer(s);
        }
        break;
    case R_MISC: {
        uint32_t changed = s->regs[R_MISC / 4] ^ value;

        s->regs[R_MISC / 4] = value;
        if (value & CK_DIS) {
            memset(s->selected, 0, sizeof(s->selected));
        }
        /* KEEP_ACTIVE describes the end of the next transaction. */
        if (gpspi_routed(s) && (changed & (0x3f | (0x3f << 7)))) {
            gpspi_cs(s, s->cs_active && ((value & CS_KEEP_ACTIVE) ||
                     (s->regs[R_CMD / 4] & CMD_USR)));
        }
        break;
    }
    case R_DMA_INT_ENA: s->int_ena = value; break;
    case R_DMA_INT_CLR: s->int_raw &= ~value; break;
    case R_DMA_INT_SET: s->int_raw |= value; break;
    default:
        s->regs[addr / 4] = value;
        break;
    }
    gpspi_update_irq(s);
}

static const MemoryRegionOps gpspi_ops = {
    .read = gpspi_read,
    .write = gpspi_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void gpspi_reset(DeviceState *dev);

static void gpspi_module_reset(void *opaque, int pin, int level)
{
    Esp32s3GpspiState *s = opaque;

    if (level && !s->in_reset) {
        gpspi_reset(DEVICE(s));
    }
    s->in_reset = level;
}

static void gpspi_gate(void *opaque, int pin, int level)
{
    Esp32s3GpspiState *s = opaque;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

    if (level && timer_pending(s->transfer_timer)) {
        s->remaining_ns = MAX(1, timer_expire_time_ns(s->transfer_timer) - now);
        timer_del(s->transfer_timer);
    } else if (!level && s->remaining_ns) {
        timer_mod(s->transfer_timer, now + s->remaining_ns);
        s->remaining_ns = 0;
    }
    s->gated = level;
}

static void gpspi_init(Object *obj)
{
    Esp32s3GpspiState *s = ESP32S3_GPSPI(obj);
    SysBusDevice *sbd = SYS_BUS_DEVICE(obj);

    memory_region_init_io(&s->iomem, obj, &gpspi_ops, s, TYPE_ESP32S3_GPSPI, REGS_SIZE);
    /*
     * Only CMD reads are lock-free; all other accesses take the BQL in
     * their callbacks. DMA completes from the virtual timer under the BQL.
     */
    memory_region_enable_lockless_io(&s->iomem);
    memory_region_set_readonly_word(&s->iomem, R_CMD, &s->regs[R_CMD / 4]);
    sysbus_init_mmio(sbd, &s->iomem);
    sysbus_init_irq(sbd, &s->irq);
    qdev_init_gpio_in_named(DEVICE(obj), gpspi_gate, "gate", 1);
    qdev_init_gpio_in_named(DEVICE(obj), gpspi_module_reset, "reset", 1);
    s->bus = ssi_create_bus(DEVICE(obj), "spi");
    s->transfer_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, gpspi_transfer, s);
}

static void gpspi_finalize(Object *obj)
{
    Esp32s3GpspiState *s = ESP32S3_GPSPI(obj);

    timer_free(s->transfer_timer);
}

static void gpspi_reset(DeviceState *dev)
{
    Esp32s3GpspiState *s = ESP32S3_GPSPI(dev);

    timer_del(s->transfer_timer);
    qatomic_set(&s->regs[R_CMD / 4], 0);
    memset(&s->regs[1], 0, sizeof(s->regs) - sizeof(s->regs[0]));
    s->remaining_ns = 0;
    if (s->spi3 || gpspi_routed(s)) {
        s->regs[R_MISC / 4] = s->spi3 ? 0x06 : 0x3e;
        s->regs[R_CLOCK / 4] = BIT(31) | (3 << 12) | (1 << 6) | 3;
        s->regs[R_USER / 4] = USER_COMMAND | BIT(7) | BIT(6);
        s->regs[R_USER1 / 4] = (23u << 27) | BIT(22) | BIT(16) | 7;
        s->regs[R_USER2 / 4] = (7 << 28) | BIT(27);
    }
    if (gpspi_routed(s)) {
        gpspi_cs(s, false);
    }
    s->int_raw = 0;
    s->int_ena = 0;
    s->transfer_bytes = 0;
    gpspi_update_irq(s);
}

static const Property gpspi_properties[] = {
    DEFINE_PROP_BOOL("spi3", Esp32s3GpspiState, spi3, false),
    DEFINE_PROP_LINK("gpio", Esp32s3GpspiState, gpio, TYPE_ESP32S3_GPIO,
                     ESP32S3GPIOState *),
    DEFINE_PROP_LINK("gdma", Esp32s3GpspiState, gdma, TYPE_ESP_GDMA,
                     ESPGdmaState *),
    DEFINE_PROP_UINT32("transaction-overhead-us", Esp32s3GpspiState,
                       transaction_overhead_us, 0),
    DEFINE_PROP_UINT32("transaction-overhead-clocks", Esp32s3GpspiState,
                       transaction_overhead_clocks, 0),
    DEFINE_PROP_UINT32("transaction-overhead-ns", Esp32s3GpspiState,
                       transaction_overhead_ns, 0),
    DEFINE_PROP_UINT32("buffer-overhead-ns", Esp32s3GpspiState,
                       buffer_overhead_ns, 0),
    DEFINE_PROP_BOOL("zero-wire-time", Esp32s3GpspiState, zero_wire_time, false),
};

static void gpspi_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    device_class_set_props(dc, gpspi_properties);
    device_class_set_legacy_reset(dc, gpspi_reset);
}

static const TypeInfo gpspi_info = {
    .name = TYPE_ESP32S3_GPSPI,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Esp32s3GpspiState),
    .instance_init = gpspi_init,
    .instance_finalize = gpspi_finalize,
    .class_init = gpspi_class_init,
};

static void gpspi_register_types(void)
{
    type_register_static(&gpspi_info);
}

type_init(gpspi_register_types)
