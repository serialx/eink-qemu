/*
 * Xteink X4 Pro physical keys: Up (GPIO0), Down (GPIO7), Power (GPIO3),
 * active low with pull-ups. X4 Classic adds Back, Confirm, Left and Right.
 * Power can be active high for the EEGOREAD A4. Use the host keyboard
 * or QOM bool properties for scripted presses e.g.
 *   qom-set /machine/x4pro-keys down true
 * "power-boot-ms" holds Power pressed that long when the RTC controller
 * signals a cold power-on ("boot" line 0), or a wake from deep sleep by a pad
 * ("boot" line 1) while Power is pressed. If no key is still down, count
 * a Power press in the last 2 s as the wake source:
 * the hand that turns the device on is still on the button while the
 * firmware checks it. Software resets, watchdog resets and timer wakes boot
 * with Power released. On Sticky, defer new direction presses until that
 * synthetic hold ends to avoid sending unintended Power combinations.
 * Keys already down at boot remain visible as intentional boot chords.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "ui/input.h"

#define TYPE_X4PRO_KEYS "x4pro-keys"
OBJECT_DECLARE_SIMPLE_TYPE(X4ProKeysState, X4PRO_KEYS)

enum {
    KEY_UP, KEY_DOWN, KEY_POWER, KEY_BACK, KEY_CONFIRM, KEY_LEFT, KEY_RIGHT,
    KEY_COUNT
};

struct X4ProKeysState {
    SysBusDevice parent_obj;
    QemuInputHandlerState *input;
    int num_keys;
    qemu_irq out[KEY_COUNT];
    QEMUTimer boot_timer;
    uint32_t power_boot_ms;
    bool power_active_high;
    bool boot_hold;
    bool defer_boot_keys;
    bool deferred[KEY_COUNT];
    bool pressed[KEY_COUNT];
    int64_t power_down_ms;      /* virtual ms Power was last pressed, or -1 */
};

/* Allow for Power being released before the reset completes. */
#define POWER_WAKE_WINDOW_MS 2000

static void keys_update(X4ProKeysState *s)
{
    for (int i = 0; i < s->num_keys; i++) {
        /* Release synthetic Power before publishing deferred key presses. */
        int k = s->defer_boot_keys ? s->num_keys - 1 - i : i;
        bool down = s->pressed[k] || (k == KEY_POWER && s->boot_hold);

        if (s->boot_hold && s->deferred[k]) {
            down = false;
        }
        qemu_set_irq(s->out[k], k == KEY_POWER && s->power_active_high ? down : !down);
    }
}

static void keys_set(X4ProKeysState *s, int k, bool down)
{
    if (k == KEY_POWER && down && !s->pressed[k]) {
        s->power_down_ms = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
    }
    if (s->defer_boot_keys && s->boot_hold && k != KEY_POWER &&
        down && !s->pressed[k]) {
        s->deferred[k] = true;
    }
    s->pressed[k] = down;
    keys_update(s);
}

static void keys_event(DeviceState *dev, QemuConsole *src, QemuInputEvent *evt)
{
    X4ProKeysState *s = X4PRO_KEYS(dev);
    QemuInputKeyEvent *key = &evt->key;
    int k;

    switch (qemu_input_linux_to_qcode(key->key)) {
    case Q_KEY_CODE_UP:        k = KEY_UP; break;
    case Q_KEY_CODE_DOWN:      k = KEY_DOWN; break;
    case Q_KEY_CODE_LEFT:      k = KEY_LEFT; break;
    case Q_KEY_CODE_RIGHT:     k = KEY_RIGHT; break;
    case Q_KEY_CODE_RET:
    case Q_KEY_CODE_KP_ENTER:  k = KEY_CONFIRM; break;
    case Q_KEY_CODE_BACKSPACE:
    case Q_KEY_CODE_ESC:       k = KEY_BACK; break;
    case Q_KEY_CODE_P:         k = KEY_POWER; break;
    default:                   return;
    }
    if (k < s->num_keys) {
        keys_set(s, k, key->down);
    }
}

static const QemuInputHandler keys_handler = {
    .name = "E-paper reader keys",
    .mask = INPUT_EVENT_MASK_KEY,
    .event = keys_event,
};

#define KEY_PROP(name, idx)                                                    \
    static bool get_##name(Object *o, Error **e) { return X4PRO_KEYS(o)->pressed[idx]; } \
    static void set_##name(Object *o, bool v, Error **e) { keys_set(X4PRO_KEYS(o), idx, v); }
KEY_PROP(up, KEY_UP)
KEY_PROP(down, KEY_DOWN)
KEY_PROP(power, KEY_POWER)
KEY_PROP(back, KEY_BACK)
KEY_PROP(confirm, KEY_CONFIRM)
KEY_PROP(left, KEY_LEFT)
KEY_PROP(right, KEY_RIGHT)

static void keys_boot_release(void *opaque)
{
    X4ProKeysState *s = opaque;

    s->boot_hold = false;
    keys_update(s);
}

/* "boot" line 0: cold power-on; line 1: woken from deep sleep by a pad. */
static void keys_boot(void *opaque, int n, int level)
{
    X4ProKeysState *s = opaque;
    int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);

    if (!level || !s->power_boot_ms) {
        return;
    }
    if (n == 1 && !s->pressed[KEY_POWER]) {
        if (s->power_down_ms < 0 || now - s->power_down_ms > POWER_WAKE_WINDOW_MS) {
            return;
        }
        /* A held key identifies the wake source better than a recent tap. */
        for (int k = 0; k < s->num_keys; k++) {
            if (s->pressed[k]) {
                return;
            }
        }
    }
    memset(s->deferred, 0, sizeof(s->deferred));
    s->boot_hold = true;
    timer_mod(&s->boot_timer, now + s->power_boot_ms);
    keys_update(s);
}

/*
 * Every reset ends the previous boot's synthetic Power hold (the keys
 * themselves stay as they are); the RTC's "boot" line starts a new one
 * for a cold power-on or a Power-pad wake. This runs in the enter phase,
 * before any hold phase, so the S3 SoC's reset (a hold phase) and the
 * C3 RTC's (exit phase) can signal the new boot after it.
 */
static void keys_reset_enter(Object *obj, ResetType type)
{
    X4ProKeysState *s = X4PRO_KEYS(obj);

    timer_del(&s->boot_timer);
    s->boot_hold = false;
}

static void keys_reset_hold(Object *obj, ResetType type)
{
    /* Physical keys keep their state across a reset; republish the levels. */
    keys_update(X4PRO_KEYS(obj));
}

static void keys_realize(DeviceState *dev, Error **errp)
{
    X4ProKeysState *s = X4PRO_KEYS(dev);

    timer_init_ms(&s->boot_timer, QEMU_CLOCK_VIRTUAL, keys_boot_release, s);
    s->input = qemu_input_handler_register(dev, &keys_handler);
    keys_update(s);
}

static void keys_unrealize(DeviceState *dev)
{
    X4ProKeysState *s = X4PRO_KEYS(dev);

    qemu_input_handler_unregister(s->input);
    timer_del(&s->boot_timer);
}

static void keys_init(Object *obj)
{
    X4ProKeysState *s = X4PRO_KEYS(obj);
    s->num_keys = KEY_POWER + 1;
    qdev_init_gpio_out(DEVICE(obj), s->out, s->num_keys);
    qdev_init_gpio_in_named(DEVICE(obj), keys_boot, "boot", 2);
    s->power_down_ms = -1;
    object_property_add_bool(obj, "up", get_up, set_up);
    object_property_add_bool(obj, "down", get_down, set_down);
    object_property_add_bool(obj, "power", get_power, set_power);
}

static void x4c_keys_init(Object *obj)
{
    X4ProKeysState *s = X4PRO_KEYS(obj);

    qdev_init_gpio_out(DEVICE(obj), &s->out[KEY_BACK], KEY_COUNT - KEY_BACK);
    s->num_keys = KEY_COUNT;
    object_property_add_bool(obj, "back", get_back, set_back);
    object_property_add_bool(obj, "confirm", get_confirm, set_confirm);
    object_property_add_bool(obj, "left", get_left, set_left);
    object_property_add_bool(obj, "right", get_right, set_right);
}

static const Property keys_properties[] = {
    DEFINE_PROP_BOOL("power-active-high", X4ProKeysState, power_active_high, false),
    DEFINE_PROP_BOOL("defer-boot-keys", X4ProKeysState, defer_boot_keys, false),
    DEFINE_PROP_UINT32("power-boot-ms", X4ProKeysState, power_boot_ms, 1500),
};

static void keys_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    ResettableClass *rc = RESETTABLE_CLASS(klass);

    dc->realize = keys_realize;
    dc->unrealize = keys_unrealize;
    rc->phases.enter = keys_reset_enter;
    rc->phases.hold = keys_reset_hold;
    device_class_set_props(dc, keys_properties);
}

static const TypeInfo keys_info = {
    .name = TYPE_X4PRO_KEYS,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(X4ProKeysState),
    .instance_init = keys_init,
    .class_init = keys_class_init,
};

static const TypeInfo x4c_keys_info = {
    .name = "x4c-keys",
    .parent = TYPE_X4PRO_KEYS,
    .instance_init = x4c_keys_init,
};

static void keys_register_types(void)
{
    type_register_static(&keys_info);
    type_register_static(&x4c_keys_info);
}

type_init(keys_register_types)
