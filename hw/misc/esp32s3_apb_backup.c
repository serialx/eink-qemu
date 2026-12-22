/*
 * ESP32-S3 APB backup DMA, contiguous Wi-Fi MAC register banks.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/module.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "system/address-spaces.h"

#define TYPE_S3_BACKUP "misc.esp32s3.apb-backup"
OBJECT_DECLARE_SIMPLE_TYPE(S3BackupState, S3_BACKUP)

#define CTRL 0x00
#define ENABLE BIT(31)
#define SAVE BIT(30)
#define START BIT(29)
#define MAP_MODE BIT(3)
#define FLOW_ERR 7
#define APB_ADDR 0x04
#define MEM_ADDR 0x08
#define RAW 0x1c
#define STATUS 0x20
#define INT_ENA 0x24
#define CLEAR 0x28
#define DATE 0xfc
#define DONE BIT(0)

struct S3BackupState {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    qemu_irq irq;
    uint32_t regs[0x100 / 4];
};

/*
 * ROM ets_backup_dma_copy uses an APB base, RAM base and word count.
 * Only access the MAC bank and internal DRAM, never another DMA engine.
 */
static void backup_copy(S3BackupState *s)
{
    uint32_t ctrl = s->regs[CTRL / 4];
    uint32_t apb = s->regs[APB_ADDR / 4];
    uint32_t ram = s->regs[MEM_ADDR / 4];
    uint32_t len = extract32(ctrl, 19, 10) * 4;
    uint32_t src = ctrl & SAVE ? apb : ram;
    uint32_t dst = ctrl & SAVE ? ram : apb;

    /* Do not treat sparse register maps as contiguous copies. */
    if ((ctrl & MAP_MODE) || ((apb | ram) & 3) ||
        apb < 0x60033000 || apb > 0x60035000 - len ||
        ram < 0x3fc88000 || ram > 0x3fd00000 - len) {
        return;
    }
    /* The second bank at 0x60034000 has no model. Use normal bus access. */
    for (uint32_t i = 0; i < len; i += 4) {
        uint32_t word;

        if (address_space_read(&address_space_memory, src + i,
                               MEMTXATTRS_UNSPECIFIED, &word, 4) != MEMTX_OK ||
            address_space_write(&address_space_memory, dst + i,
                                MEMTXATTRS_UNSPECIFIED, &word, 4) != MEMTX_OK) {
            break;
        }
    }
}

static uint64_t backup_read(void *opaque, hwaddr addr, unsigned size)
{
    S3BackupState *s = opaque;

    return s->regs[addr / 4];
}

static void backup_update_irq(S3BackupState *s)
{
    s->regs[STATUS / 4] = s->regs[RAW / 4] & s->regs[INT_ENA / 4];
    qemu_set_irq(s->irq, s->regs[STATUS / 4] != 0);
}

static void backup_write(void *opaque, hwaddr addr, uint64_t value,
                         unsigned size)
{
    S3BackupState *s = opaque;

    switch (addr) {
    case CTRL:
        /* START is a strobe. ROM re-reads CONFIG to disable the engine. */
        s->regs[CTRL / 4] = value & ~(START | FLOW_ERR);
        if ((value & ENABLE) && (value & START)) {
            backup_copy(s);
            s->regs[RAW / 4] |= DONE;
            backup_update_irq(s);
        }
        break;
    case APB_ADDR ... RAW - 4:
        s->regs[addr / 4] = value;
        break;
    case INT_ENA:
        s->regs[INT_ENA / 4] = value & 3;
        backup_update_irq(s);
        break;
    case RAW:
    case CLEAR:
        s->regs[RAW / 4] &= ~value;
        backup_update_irq(s);
        break;
    case DATE:
        s->regs[DATE / 4] = value & 0x8fffffff;
        break;
    }
}

static const MemoryRegionOps backup_ops = {
    .read = backup_read,
    .write = backup_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void backup_reset(DeviceState *dev)
{
    S3BackupState *s = S3_BACKUP(dev);

    memset(s->regs, 0, sizeof(s->regs));
    s->regs[CTRL / 4] = (50 << 9) | (8 << 4);
    s->regs[DATE / 4] = 0x2012300;
    backup_update_irq(s);
}

static void backup_init(Object *obj)
{
    S3BackupState *s = S3_BACKUP(obj);

    memory_region_init_io(&s->iomem, obj, &backup_ops, s, TYPE_S3_BACKUP,
                          sizeof(s->regs));
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}

static void backup_class_init(ObjectClass *klass, const void *data)
{
    device_class_set_legacy_reset(DEVICE_CLASS(klass), backup_reset);
}

static const TypeInfo backup_info = {
    .name = TYPE_S3_BACKUP,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(S3BackupState),
    .instance_init = backup_init,
    .class_init = backup_class_init,
};

static void backup_register_types(void)
{
    type_register_static(&backup_info);
}

type_init(backup_register_types)
