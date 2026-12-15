/*
 * ESP32S3 Interrupt Matrix
 *
 * Copyright (c) 2019-2024 Espressif Systems (Shanghai) Co. Ltd.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */

#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/error-report.h"
#include "qapi/error.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/misc/esp32s3_reg.h"
#include "hw/xtensa/esp32s3_intc.h"

#define INTMATRIX_UNINT_VALUE   6

#define INTC_DEBUG      0
#define INTC_WARNING    0

#define IRQ_MAP(cpu, input) s->irq_map[cpu][input]

static void esp32s3_intmatrix_update(Esp32s3IntMatrixState *s, int cpu,
                                    int out_index)
{
    if (s->outputs[cpu] == NULL) {
        return;
    }
    for (int i = 0; i < s->cpu[cpu]->env.config->nextint; i++) {
        if (s->cpu[cpu]->env.config->extint[i] == out_index) {
            bool level = false;

            for (int n = 0; n < ESP32S3_INT_MATRIX_INPUTS; n++) {
                if (s->irq_level[n] && IRQ_MAP(cpu, n) == out_index) {
                    level = true;
                    break;
                }
            }
            qemu_set_irq(s->outputs[cpu][i], level);
            break;
        }
    }
}

static void esp32s3_intmatrix_irq_handler(void *opaque, int n, int level)
{
    Esp32s3IntMatrixState *s = ESP32S3_INTMATRIX(opaque);

    s->irq_level[n] = level != 0;
    for (int cpu = 0; cpu < ESP32S3_CPU_COUNT; cpu++) {
        esp32s3_intmatrix_update(s, cpu, IRQ_MAP(cpu, n));
    }
}

static inline uint8_t* get_map_entry(Esp32s3IntMatrixState* s, hwaddr addr)
{
    int source_index = addr / sizeof(uint32_t);
    if (source_index >= ESP32S3_INT_MATRIX_INPUTS * ESP32S3_CPU_COUNT) {
#if INTC_DEBUG
        info_report("%s: source_index %d out of range", __func__, source_index);
#endif // INTC_DEBUG
        return NULL;
    }
    int cpu_index = source_index / ESP32S3_INT_MATRIX_INPUTS;
    source_index = source_index % ESP32S3_INT_MATRIX_INPUTS;
    return &IRQ_MAP(cpu_index, source_index);
}

/* Each CPU's block holds 99 map registers, then INTR_STATUS_0..3 (TRM 9.4). */
#define ESP32S3_INT_SOURCES        99
#define ESP32S3_INTR_STATUS_OFFSET (ESP32S3_INT_SOURCES * sizeof(uint32_t))
#define ESP32S3_INTR_STATUS_WORDS  4

static bool is_status_register(hwaddr addr)
{
    hwaddr offset = addr % (ESP32S3_INT_MATRIX_INPUTS * sizeof(uint32_t));
    return offset >= ESP32S3_INTR_STATUS_OFFSET &&
           offset < ESP32S3_INTR_STATUS_OFFSET + ESP32S3_INTR_STATUS_WORDS * sizeof(uint32_t);
}

static uint32_t read_status_word(Esp32s3IntMatrixState *s, hwaddr addr)
{
    hwaddr offset = addr % (ESP32S3_INT_MATRIX_INPUTS * sizeof(uint32_t));
    int first = (offset - ESP32S3_INTR_STATUS_OFFSET) / sizeof(uint32_t) * 32;
    uint32_t word = 0;
    for (int bit = 0; bit < 32 && first + bit < ESP32S3_INT_SOURCES; bit++) {
        if (s->irq_level[first + bit]) {
            word |= 1u << bit;
        }
    }
    return word;
}

static uint64_t esp32s3_intmatrix_read(void* opaque, hwaddr addr, unsigned int size)
{
    Esp32s3IntMatrixState *s = ESP32S3_INTMATRIX(opaque);
    /* Registers are 32 bits wide: a narrower read picks its bytes out of the word. */
    const unsigned int shift = (addr & 3) * 8;
    uint32_t word;

    addr &= ~(hwaddr)3;
    if (is_status_register(addr)) {
        word = read_status_word(s, addr);
    } else {
        uint8_t* map_entry = get_map_entry(s, addr);
        word = (map_entry != NULL) ? *map_entry : 0;
    }
    return word >> shift;
}

static void esp32s3_intmatrix_write(void* opaque, hwaddr addr, uint64_t value, unsigned int size)
{
#if INTC_DEBUG
    info_report("\x1b[31m[INTC] esp32s3_intmatrix_write  addr = %ld, value=%ld\x1b[0m", addr, value);
#endif // INTC_DEBUG
    Esp32s3IntMatrixState *s = ESP32S3_INTMATRIX(opaque);
    /* Read-only status, and bytes above a map register's 5-bit field. */
    if (is_status_register(addr) || (addr & 3)) {
        return;
    }
    uint8_t* map_entry = get_map_entry(s, addr);
    if (map_entry != NULL) {
        int cpu = addr / (ESP32S3_INT_MATRIX_INPUTS * sizeof(uint32_t));
        int old = *map_entry;

        *map_entry = value & 0x1f;
        /* Pending level interrupts follow routing changes immediately. */
        esp32s3_intmatrix_update(s, cpu, old);
        esp32s3_intmatrix_update(s, cpu, *map_entry);
    }
}

static const MemoryRegionOps esp_intmatrix_ops = {
    .read =  esp32s3_intmatrix_read,
    .write = esp32s3_intmatrix_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static void esp32s3_intmatrix_reset_hold(Object *obj, ResetType type)
{
    Esp32s3IntMatrixState *s = ESP32S3_INTMATRIX(obj);
    memset(s->irq_map, INTMATRIX_UNINT_VALUE, sizeof(s->irq_map));
    /* Sources are reset with the matrix and raise their line again if needed. */
    memset(s->irq_level, 0, sizeof(s->irq_level));
    for (int i = 0; i < ESP32S3_CPU_COUNT; ++i) {
        if (s->outputs[i] == NULL) {
            continue;
        }
        for (int int_index = 0; int_index < s->cpu[i]->env.config->nextint; ++int_index) {
            qemu_irq_lower(s->outputs[i][int_index]);
        }
    }
}

static void esp32s3_intmatrix_realize(DeviceState *dev, Error **errp)
{
    Esp32s3IntMatrixState *s = ESP32S3_INTMATRIX(dev);

    for (int i = 0; i < ESP32S3_CPU_COUNT; ++i) {
        if (s->cpu[i]) {
            s->outputs[i] = xtensa_get_extints(&s->cpu[i]->env);
        }
    }
    esp32s3_intmatrix_reset_hold(OBJECT(dev), RESET_TYPE_COLD);
}

static void esp32s3_intmatrix_init(Object *obj)
{
    Esp32s3IntMatrixState *s = ESP32S3_INTMATRIX(obj);
    SysBusDevice *sbd = SYS_BUS_DEVICE(obj);

    memory_region_init_io(&s->iomem, obj, &esp_intmatrix_ops, s,
                          TYPE_ESP32S3_INTMATRIX, ESP32S3_INT_MATRIX_INPUTS * ESP32S3_CPU_COUNT * sizeof(uint32_t));
    sysbus_init_mmio(sbd, &s->iomem);

    qdev_init_gpio_in(DEVICE(s), esp32s3_intmatrix_irq_handler, ESP32S3_INT_MATRIX_INPUTS);
}

static const Property esp32s3_intmatrix_properties[] = {
    DEFINE_PROP_LINK("cpu0", Esp32s3IntMatrixState, cpu[0], TYPE_XTENSA_CPU, XtensaCPU *),
    DEFINE_PROP_LINK("cpu1", Esp32s3IntMatrixState, cpu[1], TYPE_XTENSA_CPU, XtensaCPU *),
};

static void esp32s3_intmatrix_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    ResettableClass *rc = RESETTABLE_CLASS(klass);

    rc->phases.hold = esp32s3_intmatrix_reset_hold;
    dc->realize = esp32s3_intmatrix_realize;
    device_class_set_props(dc, esp32s3_intmatrix_properties);
}

static const TypeInfo esp32s3_intmatrix_info = {
    .name = TYPE_ESP32S3_INTMATRIX,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Esp32s3IntMatrixState),
    .instance_init = esp32s3_intmatrix_init,
    .class_init = esp32s3_intmatrix_class_init
};

static void esp32s3_intmatrix_register_types(void)
{
    type_register_static(&esp32s3_intmatrix_info);
}

type_init(esp32s3_intmatrix_register_types)
