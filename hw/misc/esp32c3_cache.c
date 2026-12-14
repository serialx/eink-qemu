/*
 * ESP32-C3 ICache emulation
 *
 * Copyright (c) 2023 Espressif Systems (Shanghai) Co. Ltd.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */


#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "qemu/timer.h"
#include "exec/icount.h"
#include "hw/core/cpu.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "hw/misc/esp32c3_cache.h"
#include "hw/misc/esp32c3_xts_aes.h"
#include "system/block-backend-io.h"
#include "hw/misc/esp32c3_reg.h"


#define CACHE_DEBUG      0
#define CACHE_WARNING    0


/**
 * @brief Checks that the enable flag is enabled in the I/O register. If that's the case,
 *        `done` flag is returned and the `enable` flag is cleared from register.
 *        Else, 0 is returned.
*/
static inline uint32_t check_and_reset_ena(uint32_t* hwreg, uint32_t ena_mask, uint32_t done_mask)
{
    uint32_t regval = *hwreg;

    if (regval & ena_mask) {
        regval &= ~ena_mask;
        regval |= done_mask;
        *hwreg = regval;
    }

    return regval;
}


/* FIFO, newest first. The two MMU aliases have distinct virtual tags. */
static bool flash_touch(ESP32C3CacheState *s, uint32_t addr)
{
    uint32_t offset = addr & (ESP32C3_EXTMEM_REGION_SIZE - 1);
    uint32_t line = addr / ESP32C3_CACHE_BLOCK_SIZE;
    uint32_t *set = s->tags[line % ARRAY_SIZE(s->tags)];
    unsigned ways = ARRAY_SIZE(s->tags[0]);

    if (s->mmu[offset / ESP32C3_PAGE_SIZE].invalid) {
        return false;
    }
    for (unsigned i = 0; i < ways; i++) {
        if (set[i] == line) {
            return false;
        }
    }
    memmove(set + 1, set, (ways - 1) * sizeof(*set));
    set[0] = line;
    return true;
}

/*
 * At 160 MHz the next line can start after 326 cycles. A tight scan
 * already spends 15 cycles per access, leaving 311 measured stall cycles.
 * The first word arrives earlier. DIO at 80 MHz delivers 4 bytes every
 * 32 CPU cycles. Scale both intervals with the configured scan penalty.
 */
static uint64_t flash_fill_ns(ESP32C3CacheState *s, uint32_t addr,
                              unsigned misses, unsigned scale)
{
    uint64_t cost = s->miss_ns;
    uint64_t service, ready;
    int64_t now, start;
    unsigned first;

    if (scale != 1) {
        return misses * (scale == 16 ? (uint64_t)s->slow_miss_ns : cost);
    }
    first = addr >= ESP32C3_ICACHE_BASE ? 135 : 104;
    first += 32 * ((addr % ESP32C3_CACHE_BLOCK_SIZE) / 4);
    service = DIV_ROUND_UP(cost * 326, 311);
    ready = DIV_ROUND_UP(cost * MIN(first, 326), 311);
    now = icount_get_progress_ns(current_cpu);
    start = MAX(now, s->fill_end_ns);
    s->fill_end_ns = start + misses * service;
    return start - now + (misses - 1) * service + ready;
}

uint64_t esp32c3_flash_access_ns(void *opaque, uint32_t addr, unsigned size,
                                unsigned scale)
{
    ESP32C3CacheState *s = opaque;
    unsigned misses;

    if (!s->icache_enable) {
        return 0;
    }
    misses = flash_touch(s, addr);
    if (addr % ESP32C3_CACHE_BLOCK_SIZE + size > ESP32C3_CACHE_BLOCK_SIZE) {
        uint32_t last = addr + size - 1;

        if (flash_touch(s, last)) {
            /* The final refill starts at the next line's first word. */
            addr = last;
            misses++;
        }
    }
    return misses ? flash_fill_ns(s, addr, misses, scale) : 0;
}

static void flash_invalidate(ESP32C3CacheState *s, uint32_t addr,
                             uint32_t blocks)
{
    uint32_t start = (addr & (ESP32C3_EXTMEM_REGION_SIZE - 1)) /
                     ESP32C3_CACHE_BLOCK_SIZE;

    if (!s->miss_ns) {
        return;
    }
    if (!blocks) {
        memset(s->tags, 0, sizeof(s->tags));
        return;
    }
    /* A changed mapping affects both aliases of the virtual page. */
    for (unsigned i = 0; i < ARRAY_SIZE(s->tags); i++) {
        uint32_t *set = s->tags[i];
        unsigned keep = 0;

        for (unsigned j = 0; j < ARRAY_SIZE(s->tags[i]); j++) {
            uint32_t line = set[j] % (ESP32C3_EXTMEM_REGION_SIZE /
                                      ESP32C3_CACHE_BLOCK_SIZE);

            if (set[j] && line - start >= blocks) {
                set[keep++] = set[j];
            }
        }
        memset(set + keep, 0, sizeof(s->tags[i]) - keep * sizeof(*set));
    }
}

static inline uint32_t esp32c3_read_mmu_value(ESP32C3CacheState *s, hwaddr reg_addr)
{
    /* Make the assumption that the address is aligned on sizeof(uint32_t) */
    const uint32_t index = reg_addr / sizeof(uint32_t);
    return (uint32_t) s->mmu[index].val;
}


static inline void esp32c3_write_mmu_value(ESP32C3CacheState *s, hwaddr reg_addr, uint32_t value)
{
    ESP32C3XtsAesClass *xts_aes_class = ESP32C3_XTS_AES_GET_CLASS(s->xts_aes);
    /* Make the assumption that the address is aligned on sizeof(uint32_t) */
    const uint32_t index = reg_addr / sizeof(uint32_t);
    /* Reserved bits shall always be 0 */
    ESP32C3MMUEntry e = { .val = value };
    /* Always keep reserved as 0 */
    e.reserved = 0;
    if (s->mmu[index].val != e.val) {
        /* Update the cache (MemoryRegion) */
        const uint32_t virtual_address = index * ESP32C3_PAGE_SIZE;
        /* The entry contains the index of the 64KB block from the flash memory */
        const uint32_t physical_address = e.page_number * ESP32C3_PAGE_SIZE;
        uint8_t* cache_data = ((uint8_t*) memory_region_get_ram_ptr(&s->dcache)) + virtual_address;

        if (e.invalid) {
            const uint32_t invalid_value = 0xdeadbeef;
            uint32_t* cache_word_data = (uint32_t*) cache_data;
            for (int i = 0; i < ESP32C3_PAGE_SIZE / sizeof(invalid_value); i++) {
                cache_word_data[i] = invalid_value;
            }
        } else {
            if (s->flash_blk != NULL) {
                blk_pread(s->flash_blk, physical_address, ESP32C3_PAGE_SIZE, cache_data, 0);
            }
            if (xts_aes_class->is_flash_enc_enabled(s->xts_aes)) {
                xts_aes_class->decrypt(s->xts_aes, physical_address, cache_data, ESP32C3_PAGE_SIZE);
            }
        }
        flash_invalidate(s, virtual_address,
                         ESP32C3_PAGE_SIZE / ESP32C3_CACHE_BLOCK_SIZE);
        s->mmu[index].val = e.val;
    }
}


static uint64_t esp32c3_cache_read(void *opaque, hwaddr addr, unsigned int size)
{
    ESP32C3CacheState *s = ESP32C3_CACHE(opaque);
    const hwaddr index = ESP32C3_CACHE_REG_IDX(addr);
    uint64_t r = 0;

    if (addr & 0x3) {
        /* Unaligned access, should we fail? */
        error_report("[QEMU] unaligned access to the cache registers");
    }

    switch(addr) {
        case A_EXTMEM_ICACHE_CTRL:
            r = s->icache_enable;
            break;
        /* For the following registers, mark the bit as done only if the feature was enabled */
        case A_EXTMEM_ICACHE_SYNC_CTRL:
            r = check_and_reset_ena(&s->regs[index],
                                    R_EXTMEM_ICACHE_SYNC_CTRL_INVALIDATE_ENA_MASK,
                                    R_EXTMEM_ICACHE_SYNC_CTRL_SYNC_DONE_MASK);
            break;
        case A_EXTMEM_ICACHE_AUTOLOAD_CTRL:
            r = check_and_reset_ena(&s->regs[index],
                                    R_EXTMEM_ICACHE_AUTOLOAD_CTRL_AUTOLOAD_ENA_MASK,
                                    R_EXTMEM_ICACHE_AUTOLOAD_CTRL_AUTOLOAD_DONE_MASK);
            break;
        case A_EXTMEM_ICACHE_PRELOAD_CTRL:
            r = check_and_reset_ena(&s->regs[index],
                                    R_EXTMEM_ICACHE_PRELOAD_CTRL_PRELOAD_ENA_MASK,
                                    R_EXTMEM_ICACHE_PRELOAD_CTRL_PRELOAD_DONE_MASK);
            break;
        case A_EXTMEM_ICACHE_FREEZE:
            r = s->regs[index];
            break;
        case A_EXTMEM_CACHE_STATE:
            /* Return the state of ICache as idle:
             * 1: Idle
             * 0: Busy/Not idle */
            r = 1 << R_EXTMEM_CACHE_STATE_ICACHE_STATE_SHIFT;
            break;
        case ESP32C3_MMU_TABLE_OFFSET ... (ESP32C3_MMU_TABLE_OFFSET + ESP32C3_MMU_SIZE):
            r = esp32c3_read_mmu_value(s, addr - ESP32C3_MMU_TABLE_OFFSET);
            break;
        default:
#if CACHE_WARNING
            warn_report("[CACHE] Unsupported read to 0x%lx", addr);
#endif
            break;
    }

#if CACHE_DEBUG
    info_report("[CACHE] Reading 0x%lx (0x%lx)", addr, r);
#endif

    return r;
}

static void esp32c3_cache_write(void *opaque, hwaddr addr, uint64_t value,
                                unsigned int size)
{
    ESP32C3CacheState *s = ESP32C3_CACHE(opaque);

    const hwaddr index = ESP32C3_CACHE_REG_IDX(addr);

    if (index < ESP32C3_CACHE_REG_COUNT) {
        switch (addr) {
            case A_EXTMEM_ICACHE_CTRL:
                s->icache_enable = value & 1;
                break;
            case A_EXTMEM_ICACHE_SYNC_CTRL:
                s->regs[index] = value;
                if (value & R_EXTMEM_ICACHE_SYNC_CTRL_INVALIDATE_ENA_MASK) {
                    unsigned a = A_EXTMEM_ICACHE_SYNC_ADDR / 4;
                    unsigned n = A_EXTMEM_ICACHE_SYNC_SIZE / 4;

                    flash_invalidate(s, s->regs[a], s->regs[n]);
                }
                break;
            case A_EXTMEM_ICACHE_FREEZE:
                if (value & R_EXTMEM_ICACHE_FREEZE_ICACHE_FREEZE_ENA_MASK) {
                    /* Enable freeze, set DONE bit */
                    s->regs[index] |= R_EXTMEM_ICACHE_FREEZE_ICACHE_FREEZE_DONE_MASK;
                } else {
                    /* Disable freeze, clear DONE bit */
                    s->regs[index] &= ~R_EXTMEM_ICACHE_FREEZE_ICACHE_FREEZE_DONE_MASK;
                }
                break;
            default:
                s->regs[index] = value;
                break;
        }
    } else if (addr >= ESP32C3_MMU_TABLE_OFFSET) {
        esp32c3_write_mmu_value(s, addr - ESP32C3_MMU_TABLE_OFFSET, value);
    }

#if CACHE_DEBUG
    info_report("[CACHE] Writing 0x%lx = %08lx", addr, value);
#endif

}

static const MemoryRegionOps esp32c3_cache_ops = {
    .read =  esp32c3_cache_read,
    .write = esp32c3_cache_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static bool esp32c3_cache_mem_accepts(void *opaque, hwaddr addr,
                                      unsigned size, bool is_write,
                                      MemTxAttrs attrs)
{
    /* Only accept operation in the cache if there are in READ access.
     * TODO: Refuse any access to the cache if disable and trigger an exception. */
    return !is_write;
}

static const MemoryRegionOps esp32c3_cache_mem_ops = {
    .write = NULL,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.accepts = esp32c3_cache_mem_accepts,
};

static void esp32c3_cache_reset_hold(Object *obj, ResetType type)
{
    ESP32C3CacheState *s = ESP32C3_CACHE(obj);
    memset(s->regs, 0, ESP32C3_CACHE_REG_COUNT * sizeof(*s->regs));

    memset(s->tags, 0, sizeof(s->tags));
    s->fill_end_ns = 0;

    /* Initialize the MMU with invalid entries */
    for (int i = 0; i < ESP32C3_MMU_TABLE_ENTRY_COUNT; i++) {
        s->mmu[i].invalid = 1;
    }

    /* On reset, autoload must be set to done (ready) */
    s->regs[ESP32C3_CACHE_REG_IDX(A_EXTMEM_ICACHE_AUTOLOAD_CTRL)] = R_EXTMEM_ICACHE_AUTOLOAD_CTRL_AUTOLOAD_DONE_MASK;
    /* Same goes for the manual preload */
    s->regs[ESP32C3_CACHE_REG_IDX(A_EXTMEM_ICACHE_PRELOAD_CTRL)] = R_EXTMEM_ICACHE_PRELOAD_CTRL_PRELOAD_DONE_MASK;
}

static void esp32c3_cache_realize(DeviceState *dev, Error **errp)
{
    /* Initialize the registers */
    esp32c3_cache_reset_hold(OBJECT(dev), RESET_TYPE_COLD);

    ESP32C3CacheState *s = ESP32C3_CACHE(dev);

    /* Make sure XTS_AES was set or issue an error */
    if (s->xts_aes == NULL) {
        error_report("[CACHE] XTS_AES controller must be set!");
    }
}

static void esp32c3_cache_init(Object *obj)
{
    ESP32C3CacheState *s = ESP32C3_CACHE(obj);
    SysBusDevice *sbd = SYS_BUS_DEVICE(obj);

    /* Since the cache I/O region and the MMU I/O region are adjacent, let's use the same MemoryRegion object
     * for both, this will simplify the machine architecture. */
    memory_region_init_io(&s->iomem, obj, &esp32c3_cache_ops, s,
                          TYPE_ESP32C3_CACHE, TYPE_ESP32C3_CACHE_IO_SIZE + ESP32C3_MMU_SIZE);

    /* Initialize the data cache area first */
    s->dcache_base = ESP32C3_DCACHE_BASE;
    memory_region_init_rom_device(&s->dcache, OBJECT(s),
                                  &esp32c3_cache_mem_ops, s,
                                  "cpu0-dcache", ESP32C3_EXTMEM_REGION_SIZE, &error_abort);

    /* Same goes for the instruction cache */
    s->icache_base = ESP32C3_ICACHE_BASE;
    memory_region_init_alias(&s->icache, OBJECT(s), "cpu0-icache", &s->dcache, 0, ESP32C3_EXTMEM_REGION_SIZE);

    sysbus_init_mmio(sbd, &s->iomem);
}

static void esp32c3_cache_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    ResettableClass *rc = RESETTABLE_CLASS(klass);

    rc->phases.hold = esp32c3_cache_reset_hold;
    dc->realize = esp32c3_cache_realize;
}

static const TypeInfo esp32c3_cache_info = {
    .name = TYPE_ESP32C3_CACHE,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(ESP32C3CacheState),
    .instance_init = esp32c3_cache_init,
    .class_init = esp32c3_cache_class_init
};

static void esp32c3_cache_register_types(void)
{
    type_register_static(&esp32c3_cache_info);
}

type_init(esp32c3_cache_register_types)
