/*
 * Seeed Sticky SSD2677. Models 3-wire SPI, revision/temperature (70/40),
 * panel setting, resolution and window (00/61/83), packed RAM (10), OTP
 * latch (E0/E6/A5), LUT upload (20), power/standby (04/02), refresh (12)
 * and deep sleep (07). BUSY is active low. Reset leaves the glass alone.
 *
 * The OTP tables are unpublished. Final shades and estimated frame counts
 * stand in for them. For uploads, integrate signed drive over the
 * 535-byte LUT. Frame counts and pixel selectors follow the SSD2677 driver
 * in FreeInk SDK 2.1.0. Voltages and physical ghosting are omitted.
 * Timing is uncalibrated, temperature fixed at 25 C. Booster, PLL, analog
 * and border settings are ignored. The glass shows the completed update.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qapi/visitor.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "hw/ssi/ssi.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "ui/console.h"
#include "ssd-panel.h"
#include "ssd-ink.h"

#define TYPE_SSD2677 "ssd2677"
OBJECT_DECLARE_SIMPLE_TYPE(Ssd2677State, SSD2677)

#define W 800
#define H 480
#define H_ADDR 680
#define LUT_GROUPS 8
#define GROUP_SIZE 11
#define LUT_HEADER 7
#define LUT_SIZE (LUT_HEADER + 6 * LUT_GROUPS * GROUP_SIZE)
#define PSR_SHD_N 0x02
#define PSR_RST_N 0x01

enum { HOLD = -1, BLACK, DARK, LIGHT, WHITE };

typedef struct Waveform {
    int8_t shade[4];
    unsigned frames;
    uint8_t levels[4][4];
    bool uploaded;
} Waveform;

struct Ssd2677State {
    SSIPeripheral parent_obj;
    QemuConsole *con;
    qemu_irq busy_n;
    qemu_irq sda_out;
    QEMUTimer busy_timer;
    uint32_t busy_ms, pon_ms, pof_ms, frame_us;
    bool portrait, redraw;
    bool power_cut; /* external VDD, independent of the 0x04 booster command */
    bool in_reset, asleep, powered, refreshing;
    int64_t refresh_start_ns;
    uint64_t refreshes, refresh_ns;

    bool sclk, sda_in, dc;
    uint8_t bits, shift, cmd;
    unsigned pos;
    uint8_t args[9];
    uint8_t psr;
    unsigned width, height;
    unsigned x0, x1, y0, y1;
    bool partial;

    bool selecting, selected;
    uint8_t bank;
    uint8_t lut[LUT_SIZE];
    Waveform wave;
    uint8_t ram[H_ADDR][W / 4];
    uint8_t shown[H][W / 4];
};

static Waveform ssd2677_otp(uint8_t bank)
{
    switch (bank) {
    case 0x08:
    case 0x0f:
    case 0x19:
    case 0x23:
        /* Equal old/new bits don't drive the glass on a DU update. */
        return (Waveform) { { HOLD, WHITE, BLACK, HOLD },
                            bank == 0x08 ? 36 : bank == 0x0f ? 30 :
                            bank == 0x19 ? 24 : 18 };
    case 0xf1: /* Also warm mono, which only sends 00 and 11. */
    case 0xfa:
        return (Waveform) { { BLACK, DARK, LIGHT, WHITE },
                            bank == 0xf1 ? 120 : 96 };
    case 0xe8:
    case 0xeb:
    case 0xee:
    default:
        return (Waveform) { { BLACK, WHITE, BLACK, WHITE },
                            bank == 0xe8 ? 126 : bank == 0xeb ? 108 : 90 };
    }
}

/* Active-low six-bit counters with permuted bit positions. */
static unsigned ssd2677_count(uint8_t value)
{
    static const uint8_t bits[] = { 4, 7, 6, 1, 0, 3 };
    unsigned count = 0;

    for (int i = 0; i < 6; i++) {
        if (!(value & (1 << bits[i]))) {
            count |= 1 << i;
        }
    }
    return count;
}

static Waveform ssd2677_upload(const uint8_t *lut)
{
    /* Each level byte drives three phases. The fourth is unused. */
    static const uint8_t white[] = { 5, 3, 1 };
    static const uint8_t black[] = { 2, 0, 6 };
    Waveform wave = { .uploaded = true };

    /* Row zero is VCOM, rows one through four are 00, 01, 10, 11. */
    for (int row = 0; row < 6; row++) {
        SsdInk ink = { .high = SSD_SWING };
        unsigned frames = 0;

        for (int g = 0; g < LUT_GROUPS; g++) {
            const uint8_t *p = lut + LUT_HEADER +
                               (row * LUT_GROUPS + g) * GROUP_SIZE;
            int repeats = ssd2677_count(p[0]);

            for (int r = 0; r < repeats; r++) {
                for (int i = 0; i < 8; i++) {
                    int duration = ssd2677_count(p[i + 3]);
                    uint8_t active = ~p[1 + i / 4];
                    int phase = i % 4;

                    frames += duration;
                    if (phase != 3) {
                        int sign = ((active >> white[phase]) & 1) -
                                   ((active >> black[phase]) & 1);

                        ssd_ink_drive(&ink, sign * duration * (SSD_SWING / 7));
                    }
                }
            }
        }
        wave.frames = MAX(wave.frames, frames);
        if (row >= 1 && row <= 4) {
            ssd_ink_levels(ink, wave.levels[row - 1]);
        }
    }
    return wave;
}

static void ssd2677_finish_frame(Ssd2677State *s)
{
    unsigned x0 = s->partial ? s->x0 : 0;
    unsigned y0 = s->partial ? s->y0 : 0;
    unsigned x1 = s->partial ? s->x1 : s->width;
    unsigned y1 = s->partial ? s->y1 : s->height;
    /* The visible 480 gates are at opposite ends for the two scan orders. */
    bool reverse = s->psr & 8;
    unsigned base = reverse || s->height <= H ? 0 : s->height - H;

    y0 = MAX(y0, base);
    y1 = MIN(y1, base + H);
    for (unsigned r = y0; r < y1; r++) {
        unsigned y = reverse ? H - 1 - r : r - base;

        for (unsigned c = x0; c < x1; c++) {
            unsigned x = (s->psr & 4) ? c : W - 1 - c;
            int code = (s->ram[r][c / 4] >> (6 - 2 * (c % 4))) & 3;
            int shade = s->wave.shade[code];
            int shift = 6 - 2 * (x % 4);
            uint8_t *b = &s->shown[y][x / 4];

            if (s->wave.uploaded) {
                shade = s->wave.levels[code][(*b >> shift) & 3];
            }
            if (shade != HOLD) {
                *b = (*b & ~(3 << shift)) | (shade << shift);
            }
        }
    }
    s->redraw = true;
}

static void ssd2677_present(Ssd2677State *s, bool cs);

static void ssd2677_busy_done(void *opaque)
{
    Ssd2677State *s = opaque;

    if (s->refreshing) {
        ssd2677_finish_frame(s);
        s->refreshing = false;
        s->refreshes++;
        s->refresh_ns += qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) -
                         s->refresh_start_ns;
    }
    /* CS and D/C may already be selecting the temperature result. */
    ssd2677_present(s, s->parent_obj.cs);
    qemu_set_irq(s->busy_n, 1);
}

static void ssd2677_busy(Ssd2677State *s, uint64_t us)
{
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

    qemu_set_irq(s->busy_n, 0);
    us = MIN(us, (INT64_MAX - now) / 1000);
    timer_mod(&s->busy_timer, now + us * 1000);
}

static void ssd2677_command(Ssd2677State *s, uint8_t cmd)
{
    s->cmd = cmd;
    s->pos = 0;
    switch (cmd) {
    case 0x02:
    case 0x04:
        if (s->psr & PSR_SHD_N) {
            uint64_t ms = cmd == 0x04 ? s->pon_ms : s->pof_ms;

            s->powered = cmd == 0x04;
            ssd2677_busy(s, ms * 1000);
        }
        break;
    case 0x12:
        if (s->powered) {
            uint64_t us = s->busy_ms ? (uint64_t)s->busy_ms * 1000 :
                          (uint64_t)s->wave.frames * s->frame_us;

            s->refreshing = true;
            s->refresh_start_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
            ssd2677_busy(s, MAX(1000, us));
        }
        break;
    case 0x40:
        ssd2677_busy(s, 2000);
        break;
    case 0x91:
        s->partial = true;
        break;
    case 0x92:
        s->partial = false;
        break;
    case 0xa5:
        if (s->selected) {
            s->wave = ssd2677_otp(s->bank);
            s->selected = false;
            s->selecting = false;
            ssd2677_busy(s, 2000);
        }
        break;
    }
}

static void ssd2677_write_ram(Ssd2677State *s, uint8_t data)
{
    unsigned x = s->partial ? s->x0 : 0;
    unsigned y = s->partial ? s->y0 : 0;
    unsigned end = s->partial ? s->x1 : s->width;
    unsigned bottom = s->partial ? s->y1 : s->height;
    unsigned stride;

    if (x >= end || y >= bottom) {
        return;
    }
    stride = (end - x) / 4;
    if (s->pos < stride * (bottom - y)) {
        s->ram[y + s->pos / stride][x / 4 + s->pos % stride] = data;
        s->pos++;
    }
}

static void ssd2677_reset_regs(Ssd2677State *s);

static void ssd2677_data(Ssd2677State *s, uint8_t data)
{
    uint8_t *a = s->args;

    if (s->cmd == 0x10) {
        ssd2677_write_ram(s, data);
        return;
    }
    if (s->cmd == 0x20) {
        if (s->pos < LUT_SIZE) {
            s->lut[s->pos++] = data;
            if (s->pos == LUT_SIZE) {
                s->wave = ssd2677_upload(s->lut);
            }
        }
        return;
    }
    if (s->pos >= sizeof(s->args)) {
        return;
    }
    a[s->pos++] = data;
    switch (s->cmd) {
    case 0x00:
        if (s->pos == 1) {
            s->psr = data;
            if (!(data & PSR_RST_N)) {
                ssd2677_reset_regs(s);
                ssd2677_busy(s, 2000);
            }
        } else if (s->pos == 2) {
            ssd2677_busy(s, 1000);
        }
        break;
    case 0x07:
        if (s->pos == 1 && data == 0xa5) {
            s->asleep = true;
            s->powered = false;
            ssd2677_busy(s, 1000);
        }
        break;
    case 0x61:
        if (s->pos == 4) {
            /* Sticky programs 680 gates but transfers only 480 rows. */
            s->width = MIN(W, lduw_be_p(a) & ~3);
            s->height = MIN(H_ADDR, lduw_be_p(a + 2));
        }
        break;
    case 0x83:
    case 0x90:
        if (s->pos == 9) {
            s->x0 = lduw_be_p(a) & ~3;
            s->x1 = MIN(s->width, (lduw_be_p(a + 2) | 3) + 1);
            s->y0 = lduw_be_p(a + 4);
            s->y1 = MIN(s->height, lduw_be_p(a + 6) + 1);
            if (s->cmd == 0x83) {
                s->partial = data & 1;
            }
        }
        break;
    case 0xe0:
        s->selecting = data == 0x12;
        s->selected = false;
        break;
    case 0xe6:
        s->bank = data;
        s->selected = s->selecting;
        break;
    case 0xe9:
        ssd2677_busy(s, 1000);
        break;
    }
}

static bool ssd2677_reading(Ssd2677State *s)
{
    return s->dc && !s->power_cut && !s->in_reset && !s->asleep &&
           (s->cmd == 0x70 || s->cmd == 0x40);
}

static uint8_t ssd2677_read(Ssd2677State *s)
{
    static const uint8_t id[] = { 7, 1, 1 };

    if (s->cmd == 0x40) {
        return s->pos == 0 ? 25 : 0;
    }
    return s->pos < sizeof(id) ? id[s->pos] : 0xff;
}

static uint32_t ssd2677_transfer(SSIPeripheral *dev, uint32_t data)
{
    Ssd2677State *s = SSD2677(dev);

    if (s->power_cut || s->in_reset || s->asleep ||
        timer_pending(&s->busy_timer)) {
        return 0;
    }
    if (!s->dc) {
        ssd2677_command(s, data);
    } else if (ssd2677_reading(s)) {
        uint8_t reply = ssd2677_read(s);

        s->pos++;
        return reply;
    } else {
        ssd2677_data(s, data);
    }
    return 0;
}

static void ssd2677_present(Ssd2677State *s, bool cs)
{
    int level = cs || timer_pending(&s->busy_timer) || !ssd2677_reading(s) ? 1 :
                (ssd2677_read(s) >> (7 - s->bits)) & 1;

    qemu_set_irq(s->sda_out, level);
}

static void ssd2677_set_sclk(void *opaque, int n, int level)
{
    Ssd2677State *s = SSD2677(opaque);

    if (s->sclk == !!level) {
        return;
    }
    s->sclk = level;
    if (s->parent_obj.cs || s->power_cut || s->in_reset || s->asleep) {
        return;
    }
    if (timer_pending(&s->busy_timer)) {
        return;
    }
    if (ssd2677_reading(s)) {
        /* The host can sample before or on the rising edge. */
        if (!level) {
            if (++s->bits == 8) {
                s->bits = 0;
                s->pos++;
            }
            ssd2677_present(s, false);
        }
    } else if (level) {
        s->shift = (s->shift << 1) | s->sda_in;
        if (++s->bits == 8) {
            s->bits = 0;
            ssd2677_transfer(&s->parent_obj, s->shift);
        }
    }
}

static void ssd2677_set_sda(void *opaque, int n, int level)
{
    SSD2677(opaque)->sda_in = level;
}

static void ssd2677_set_dc(void *opaque, int n, int level)
{
    Ssd2677State *s = SSD2677(opaque);

    if (s->dc != !!level) {
        s->bits = 0;
        s->dc = level;
    }
    ssd2677_present(s, s->parent_obj.cs);
}

static int ssd2677_set_cs(SSIPeripheral *dev, bool level)
{
    Ssd2677State *s = SSD2677(dev);

    s->bits = 0;
    ssd2677_present(s, level);
    return 0;
}

static void ssd2677_reset_regs(Ssd2677State *s)
{
    s->cmd = 0xff;
    s->bits = s->pos = 0;
    s->asleep = s->powered = s->refreshing = false;
    s->selecting = s->selected = false;
    s->psr = 0x2f;
    s->partial = false;
    s->x0 = s->y0 = 0;
    s->x1 = s->width = W;
    s->y1 = s->height = H_ADDR;
    s->wave = ssd2677_otp(0xee);
}

static void ssd2677_set_rst(void *opaque, int n, int level)
{
    Ssd2677State *s = SSD2677(opaque);

    if (s->power_cut) {
        s->in_reset = !level;
        return;
    }
    if (!level) {
        timer_del(&s->busy_timer);
        s->in_reset = true;
        ssd2677_reset_regs(s);
        qemu_set_irq(s->busy_n, 0);
        qemu_set_irq(s->sda_out, 1);
    } else if (s->in_reset) {
        s->in_reset = false;
        ssd2677_busy(s, 2000);
    }
}

static void ssd2677_set_power(void *opaque, int n, int level)
{
    Ssd2677State *s = SSD2677(opaque);

    if (s->power_cut == !level) {
        return;
    }
    s->power_cut = !level;
    if (s->power_cut) {
        /* Discard the unfinished frame, keeping the pigment on the glass. */
        timer_del(&s->busy_timer);
        ssd2677_reset_regs(s);
        s->shift = s->bank = 0;
        memset(s->args, 0, sizeof(s->args));
        memset(s->lut, 0, sizeof(s->lut));
        memset(s->ram, 0xff, sizeof(s->ram));
        qemu_set_irq(s->sda_out, 1);
    }
    qemu_set_irq(s->busy_n, s->power_cut || !s->in_reset);
}

static bool ssd2677_update_display(void *opaque)
{
    Ssd2677State *s = opaque;

    if (s->redraw) {
        s->redraw = false;
        ssd_panel_draw(s->con, s->portrait, &s->shown[0][0], W, H);
    }
    return true;
}

static void ssd2677_invalidate(void *opaque)
{
    SSD2677(opaque)->redraw = true;
}

static const GraphicHwOps ssd2677_ops = {
    .invalidate = ssd2677_invalidate,
    .gfx_update = ssd2677_update_display,
};

static void ssd2677_realize(SSIPeripheral *d, Error **errp)
{
    DeviceState *dev = DEVICE(d);
    Ssd2677State *s = SSD2677(d);

    ssd2677_reset_regs(s);
    memset(s->ram, 0xff, sizeof(s->ram));
    memset(s->shown, 0xff, sizeof(s->shown));
    s->redraw = true;
    s->con = qemu_graphic_console_create(dev, 0, &ssd2677_ops, s);
    qemu_console_resize(s->con, s->portrait ? H : W, s->portrait ? W : H);
    timer_init_ns(&s->busy_timer, QEMU_CLOCK_VIRTUAL, ssd2677_busy_done, s);
    qdev_init_gpio_in_named(dev, ssd2677_set_power, "power", 1);
    qdev_init_gpio_in_named(dev, ssd2677_set_dc, "dc", 1);
    qdev_init_gpio_in_named(dev, ssd2677_set_rst, "rst", 1);
    qdev_init_gpio_in_named(dev, ssd2677_set_sclk, "sclk", 1);
    qdev_init_gpio_in_named(dev, ssd2677_set_sda, "sda", 1);
    qdev_init_gpio_out_named(dev, &s->busy_n, "busy", 1);
    qdev_init_gpio_out_named(dev, &s->sda_out, "sda-out", 1);
}

static const Property ssd2677_properties[] = {
    DEFINE_PROP_UINT32("busy-ms", Ssd2677State, busy_ms, 0),
    DEFINE_PROP_UINT32("pon-ms", Ssd2677State, pon_ms, 10),
    DEFINE_PROP_UINT32("pof-ms", Ssd2677State, pof_ms, 10),
    DEFINE_PROP_UINT32("frame-us", Ssd2677State, frame_us, 16667),
    DEFINE_PROP_BOOL("portrait", Ssd2677State, portrait, true),
};

static bool ssd2677_get_busy(Object *obj, Error **errp)
{
    Ssd2677State *s = SSD2677(obj);

    return !s->power_cut && (s->in_reset || timer_pending(&s->busy_timer));
}

static void ssd2677_get_refreshes(Object *obj, Visitor *v, const char *name,
                                  void *opaque, Error **errp)
{
    uint64_t n = SSD2677(obj)->refreshes;
    visit_type_uint64(v, name, &n, errp);
}

static void ssd2677_get_refresh_ns(Object *obj, Visitor *v, const char *name,
                                   void *opaque, Error **errp)
{
    uint64_t ns = SSD2677(obj)->refresh_ns;
    visit_type_uint64(v, name, &ns, errp);
}

static void ssd2677_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    SSIPeripheralClass *k = SSI_PERIPHERAL_CLASS(klass);

    k->realize = ssd2677_realize;
    k->transfer = ssd2677_transfer;
    k->set_cs = ssd2677_set_cs;
    k->cs_polarity = SSI_CS_LOW;
    device_class_set_props(dc, ssd2677_properties);
    object_class_property_add_bool(klass, "busy", ssd2677_get_busy, NULL);
    object_class_property_add(klass, "refreshes", "uint64",
                              ssd2677_get_refreshes, NULL, NULL, NULL);
    object_class_property_add(klass, "refresh-ns", "uint64",
                              ssd2677_get_refresh_ns, NULL, NULL, NULL);
}

static const TypeInfo ssd2677_info = {
    .name = TYPE_SSD2677,
    .parent = TYPE_SSI_PERIPHERAL,
    .instance_size = sizeof(Ssd2677State),
    .class_init = ssd2677_class_init,
};

static void ssd2677_register_types(void)
{
    type_register_static(&ssd2677_info);
}

type_init(ssd2677_register_types)
