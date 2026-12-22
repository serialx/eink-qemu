/*
 * Silead GSLX680 / GSL1680 on the EEGOREAD A4
 *
 * F0 selects a 128-byte RAM window. E0 stops and restarts scanning, E4
 * and BC are storage. Any complete RAM word stands in for a firmware
 * upload. No code is executed: B0/B4 simulate self-test and a 100 Hz
 * scan counter. The 80 report holds one contact or the bezel key. INT
 * pulses high on contact, while held and once on lift (timing estimated).
 * Based on the A4 demo, FreeInk SDK and gslx680-lab host interface notes.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/i2c/i2c.h"
#include "ui/input.h"

#define TYPE_GSLX680 "gslx680"
OBJECT_DECLARE_SIMPLE_TYPE(GSLX680State, GSLX680)

#define GSL_REPORT   0x80
#define GSL_CHECK    0xb0
#define GSL_COUNTER  0xb4
#define GSL_CONTROL  0xe0
#define GSL_PAGE     0xf0
#define GSL_ID       0xfc
#define GSL_SCAN_MS  10
#define GSL_TAP_MS   100
#define GSL_WIDTH    552
#define GSL_HEIGHT   768

typedef enum GSLTouchMap {
    GSL_FITTED,
    GSL_FIVE_POINT,
    GSL_LINEAR,
} GSLTouchMap;

static const char *const gsl_maps[] = {
    [GSL_FITTED] = "fitted",
    [GSL_FIVE_POINT] = "five-point",
    [GSL_LINEAR] = "linear",
};

typedef struct GSLButton {
    bool down;
    QEMUTimer *hold;
} GSLButton;

struct GSLX680State {
    I2CSlave parent_obj;
    uint8_t ram[256][128];
    uint8_t regs[256];
    uint8_t ptr;
    uint8_t word_bytes;
    bool ptr_next;
    bool uploaded;
    bool rst;
    bool running;
    int64_t started_ms;
    qemu_irq irq;
    QEMUTimer *scan_timer;
    QEMUTimer *pulse_timer;

    GSLTouchMap map;
    bool touch;
    bool home;
    unsigned x, y;
    QEMUTimer *tap_timer;
    QEMUTimer *home_timer;
    QemuInputHandlerState *input;
    unsigned host_x, host_y;
    GSLButton left;
    GSLButton right;
    bool host_pressed;
    bool host_changed;
    uint32_t host_touch_ms;
};

/* Convert portrait pixels to coordinates on the A4 digitizer. */
static void gsl_raw(GSLX680State *s, int *rx, int *ry)
{
    static const int corner[][2] = {
        {720, 94}, {694, 560}, {392, 558}, {374, 97},
    };
    int dx = ((int)s->x - 276) * 138;
    int dy = ((int)s->y - 306) * 196;
    int scale = 2 * 138 * 196;
    int i, j, a, b;

    if (s->map != GSL_FIVE_POINT) {
        int x = s->x;
        int y = s->y;

        if (s->map == GSL_FITTED) {
            /* Native crop [12,779] x [28,553], rotated into portrait. */
            x = MAX(0, (x * 525 + 275) / 551 - 2);
            y = MIN(y + 12, 767);
        }
        *rx = 920 - MAX(1, DIV_ROUND_UP(y * 920, 767));
        *ry = DIV_ROUND_UP(x * 680, 551);
        /* A zero record is padding. Raw Y = 1 still maps to pixel zero. */
        if (s->map == GSL_FITTED && !*rx && !*ry) {
            *ry = 1;
        }
        return;
    }

    /* The larger normalized displacement selects the edge of the fan. */
    if (abs(dx) > abs(dy)) {
        i = dx > 0 ? 1 : 3;
        a = abs(dx) - (dx > 0 ? dy : -dy);
        b = 2 * abs(dx) - a;
    } else {
        i = dy > 0 ? 2 : 0;
        a = abs(dy) + (dy > 0 ? dx : -dx);
        b = 2 * abs(dy) - a;
    }
    j = (i + 1) % 4;
    *rx = ((scale - a - b) * 549 + a * corner[i][0] +
           b * corner[j][0] + scale / 2) / scale;
    *ry = ((scale - a - b) * 337 + a * corner[i][1] +
           b * corner[j][1] + scale / 2) / scale;
    /* At the glass edges use the full sensor extent. X >= 920 is bezel. */
    *rx = s->y == 0 ? 919 : s->y == GSL_HEIGHT - 1 ? 0 : CLAMP(*rx, 0, 919);
    *ry = s->x == 0 ? 0 : s->x == GSL_WIDTH - 1 ? 680 : CLAMP(*ry, 0, 680);
}

static void gsl_pulse_end(void *opaque)
{
    GSLX680State *s = opaque;

    qemu_irq_lower(s->irq);
}

static bool gsl_held(GSLButton *button)
{
    return button->down || (button->hold && timer_pending(button->hold));
}

static void gsl_report(void *opaque)
{
    GSLX680State *s = opaque;
    uint8_t *frame = &s->regs[GSL_REPORT];
    int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
    bool home = s->home || gsl_held(&s->right);
    bool down = s->touch || gsl_held(&s->left) || home;

    if (!s->running || (!down && !frame[0])) {
        return;
    }

    memset(frame, 0, 8);
    if (down) {
        frame[0] = 1;
        if (home) {
            stl_le_p(frame + 4, 0x03a01020);
        } else {
            int rx, ry;

            gsl_raw(s, &rx, &ry);
            stw_le_p(frame + 4, ry);
            stw_le_p(frame + 6, rx);
        }
        timer_mod(s->scan_timer, now + GSL_SCAN_MS);
    } else {
        timer_del(s->scan_timer);
    }
    qemu_irq_lower(s->irq);
    qemu_irq_raise(s->irq);
    timer_mod(s->pulse_timer, now + 1);
}

static void gsl_stop(GSLX680State *s)
{
    s->running = false;
    memset(&s->regs[GSL_REPORT], 0, 8);
    memset(&s->regs[GSL_CHECK], 0, 8);
    timer_del(s->scan_timer);
    timer_del(s->pulse_timer);
    qemu_irq_lower(s->irq);
}

static int gsl_event(I2CSlave *i2c, enum i2c_event event)
{
    GSLX680State *s = GSLX680(i2c);

    if (!s->rst && (event == I2C_START_SEND || event == I2C_START_RECV)) {
        return -1;
    }
    if (event == I2C_START_SEND) {
        s->ptr_next = true;
    } else if (event == I2C_START_RECV && s->running) {
        int64_t ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) - s->started_ms;

        stl_le_p(&s->regs[GSL_COUNTER], ms / GSL_SCAN_MS);
    }
    return 0;
}

static uint8_t gsl_recv(I2CSlave *i2c)
{
    GSLX680State *s = GSLX680(i2c);
    uint8_t reg = s->ptr++;

    if (reg < GSL_REPORT) {
        return s->ram[s->regs[GSL_PAGE]][reg];
    }
    return s->regs[reg];
}

static int gsl_send(I2CSlave *i2c, uint8_t data)
{
    GSLX680State *s = GSLX680(i2c);
    uint8_t reg;

    if (s->ptr_next) {
        s->ptr_next = false;
        s->ptr = data;
        s->word_bytes = 0;
        return 0;
    }
    reg = s->ptr++;
    if (reg < GSL_REPORT) {
        s->ram[s->regs[GSL_PAGE]][reg] = data;
        if (!(reg & 3)) {
            s->word_bytes = 0;
        }
        s->word_bytes++;
        s->uploaded |= s->word_bytes == 4;
    } else if (reg == GSL_CONTROL) {
        s->regs[reg] = data;
        if (data == 0x88) {
            gsl_stop(s);
        } else if (!data && s->uploaded) {
            s->running = true;
            s->started_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
            stl_le_p(&s->regs[GSL_CHECK], 0x5a5a5a5a);
            gsl_report(s);
        }
    } else if (reg >= GSL_COUNTER + 4 && reg < GSL_ID) {
        s->regs[reg] = data;
    }
    return 0;
}

static void gsl_release(void *opaque)
{
    GSLX680State *s = opaque;

    s->touch = false;
    gsl_report(s);
}

static void gsl_home_end(void *opaque)
{
    GSLX680State *s = opaque;

    s->home = false;
    gsl_report(s);
}

static void gsl_input_event(DeviceState *dev, QemuConsole *src,
                            QemuInputEvent *evt)
{
    GSLX680State *s = GSLX680(dev);

    if (evt->type == INPUT_EVENT_KIND_ABS) {
        InputMoveEvent *move = &evt->abs;

        if (move->axis == INPUT_AXIS_X) {
            s->host_x = qemu_input_scale_axis(move->value, INPUT_EVENT_ABS_MIN,
                            INPUT_EVENT_ABS_MAX, 0, GSL_WIDTH - 1);
        } else if (move->axis == INPUT_AXIS_Y) {
            s->host_y = qemu_input_scale_axis(move->value, INPUT_EVENT_ABS_MIN,
                            INPUT_EVENT_ABS_MAX, 0, GSL_HEIGHT - 1);
        }
    } else if (evt->type == INPUT_EVENT_KIND_BTN) {
        GSLButton *button;

        if (evt->btn.button == INPUT_BUTTON_LEFT) {
            button = &s->left;
        } else if (evt->btn.button == INPUT_BUTTON_RIGHT) {
            button = &s->right;
        } else {
            return;
        }
        if (evt->btn.down != button->down) {
            button->down = evt->btn.down;
            s->host_pressed |= button == &s->left && button->down;
            s->host_changed = true;
            if (button->down && s->host_touch_ms) {
                timer_mod(button->hold, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) +
                          s->host_touch_ms);
            }
        }
    }
}

static void gsl_input_sync(DeviceState *dev)
{
    GSLX680State *s = GSLX680(dev);

    /* Hover must not move a click retained for the next guest poll. */
    if (s->left.down || s->host_pressed) {
        s->x = s->host_x;
        s->y = s->host_y;
        s->host_changed = true;
    }
    if (s->host_changed) {
        gsl_report(s);
    }
    s->host_pressed = false;
    s->host_changed = false;
}

static const QemuInputHandler gsl_input_handler = {
    .name = "GSLX680 touchscreen",
    .mask = INPUT_EVENT_MASK_BTN | INPUT_EVENT_MASK_ABS,
    .event = gsl_input_event,
    .sync = gsl_input_sync,
};

static bool gsl_point(GSLX680State *s, const char *str, Error **errp)
{
    unsigned x, y;
    char end;

    if (sscanf(str, "%u,%u%c", &x, &y, &end) != 2 ||
        x >= GSL_WIDTH || y >= GSL_HEIGHT) {
        error_setg(errp, "expected X,Y with X < 552 and Y < 768");
        return false;
    }
    s->x = x;
    s->y = y;
    return true;
}

static void gsl_set_touch(Object *obj, const char *str, Error **errp)
{
    GSLX680State *s = GSLX680(obj);
    bool up = !strcmp(str, "up");

    if (up || gsl_point(s, str, errp)) {
        timer_del(s->tap_timer);
        s->touch = !up;
        gsl_report(s);
    }
}

static bool gsl_get_home(Object *obj, Error **errp)
{
    GSLX680State *s = GSLX680(obj);

    return s->home || gsl_held(&s->right);
}

static void gsl_set_home(Object *obj, bool value, Error **errp)
{
    GSLX680State *s = GSLX680(obj);

    timer_del(s->home_timer);
    s->home = value;
    gsl_report(s);
}

static void gsl_set_tap(Object *obj, const char *str, Error **errp)
{
    GSLX680State *s = GSLX680(obj);
    int64_t end = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + GSL_TAP_MS;

    if (!strcmp(str, "home")) {
        gsl_set_home(obj, true, errp);
        timer_mod(s->home_timer, end);
    } else if (gsl_point(s, str, errp)) {
        s->touch = true;
        gsl_report(s);
        timer_mod(s->tap_timer, end);
    }
}

static void gsl_reset(GSLX680State *s)
{
    gsl_stop(s);
    memset(s->ram, 0, sizeof(s->ram));
    memset(s->regs, 0, sizeof(s->regs));
    stl_le_p(&s->regs[GSL_ID], 0xb4820000);
    s->uploaded = false;
    s->ptr = 0;
    s->ptr_next = false;
}

static void gsl_rst_in(void *opaque, int n, int level)
{
    GSLX680State *s = opaque;

    if (s->rst && !level) {
        gsl_reset(s);
    }
    s->rst = level;
}

static void gsl_reset_hold(Object *obj, ResetType type)
{
    GSLX680State *s = GSLX680(obj);

    gsl_reset(s);
    timer_del(s->tap_timer);
    timer_del(s->home_timer);
    timer_del(s->left.hold);
    timer_del(s->right.hold);
    s->home = s->touch = false;
    s->left.down = s->right.down = false;
    s->host_pressed = false;
    s->host_changed = false;
}

static void gsl_realize(DeviceState *dev, Error **errp)
{
    GSLX680State *s = GSLX680(dev);

    s->scan_timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, gsl_report, s);
    s->pulse_timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, gsl_pulse_end, s);
    s->tap_timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, gsl_release, s);
    s->home_timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, gsl_home_end, s);
    s->left.hold = timer_new_ms(QEMU_CLOCK_VIRTUAL, gsl_report, s);
    s->right.hold = timer_new_ms(QEMU_CLOCK_VIRTUAL, gsl_report, s);
    s->input = qemu_input_handler_register(dev, &gsl_input_handler);
    qemu_input_handler_activate(s->input);
}

static void gsl_unrealize(DeviceState *dev)
{
    GSLX680State *s = GSLX680(dev);

    qemu_input_handler_unregister(s->input);
    timer_free(s->scan_timer);
    timer_free(s->pulse_timer);
    timer_free(s->tap_timer);
    timer_free(s->home_timer);
    timer_free(s->left.hold);
    timer_free(s->right.hold);
}

static void gsl_init(Object *obj)
{
    GSLX680State *s = GSLX680(obj);

    s->rst = true;
    qdev_init_gpio_out_named(DEVICE(obj), &s->irq, "int", 1);
    qdev_init_gpio_in_named(DEVICE(obj), gsl_rst_in, "rst", 1);
}

static const Property gsl_properties[] = {
    DEFINE_PROP_UINT32("host-touch-ms", GSLX680State, host_touch_ms, 100),
};

static char *gsl_get_map(Object *obj, Error **errp)
{
    return g_strdup(gsl_maps[GSLX680(obj)->map]);
}

static void gsl_set_map(Object *obj, const char *value, Error **errp)
{
    for (size_t i = 0; i < ARRAY_SIZE(gsl_maps); i++) {
        if (!strcmp(gsl_maps[i], value)) {
            GSLX680(obj)->map = i;
            return;
        }
    }
    error_setg(errp, "touch-map must be fitted, five-point or linear");
}

static void gsl_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    I2CSlaveClass *sc = I2C_SLAVE_CLASS(klass);
    ResettableClass *rc = RESETTABLE_CLASS(klass);

    dc->realize = gsl_realize;
    dc->unrealize = gsl_unrealize;
    sc->event = gsl_event;
    sc->recv = gsl_recv;
    sc->send = gsl_send;
    rc->phases.hold = gsl_reset_hold;
    device_class_set_props(dc, gsl_properties);
    object_class_property_add_str(klass, "touch-map", gsl_get_map, gsl_set_map);
    object_class_property_add_str(klass, "touch", NULL, gsl_set_touch);
    object_class_property_add_str(klass, "tap", NULL, gsl_set_tap);
    object_class_property_add_bool(klass, "home", gsl_get_home, gsl_set_home);
}

static const TypeInfo gsl_info = {
    .name = TYPE_GSLX680,
    .parent = TYPE_I2C_SLAVE,
    .instance_size = sizeof(GSLX680State),
    .instance_init = gsl_init,
    .class_init = gsl_class_init,
};

static void gsl_register_types(void)
{
    type_register_static(&gsl_info);
}

type_init(gsl_register_types)
