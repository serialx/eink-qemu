/*
 * Espressif RISC-V CPU
 *
 * Copyright (c) 2023 Espressif Systems (Shanghai) Co. Ltd.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 or
 * (at your option) any later version.
 */
#include "qemu/osdep.h"
#include "qemu/timer.h"
#include "qapi/error.h"
#include "system/reset.h"
#include "hw/core/irq.h"
#include "hw/core/qdev-properties.h"
#include "esp_cpu.h"
#include "tcg/csr.h"

#define BIT_SET(reg, bit)   ((reg) & BIT(bit))
#define CLEAR_BIT(reg, bit) do { (reg) &= ~BIT(bit); } while (0)
#define SET_BIT(reg, bit)   do { (reg) |= BIT(bit); } while (0)

/* CSR-related */
#define ESP_CPU_CSR_PCER_M      0x7E0
#define ESP_CPU_CSR_PCMR_M      0x7E1
#define ESP_CPU_CSR_MCYCLE_M    0x7E2

/* The RISC-V core in QEMU doesn't support the triggers used in ESP32-C3
 * tcontrol is not supported either. So let's override all the debug registers
 */
#define ESP_CPU_CSR_TSELECT     0x7A0
#define ESP_CPU_CSR_TDATA1      0x7A1
#define ESP_CPU_CSR_TDATA2      0x7A2
#define ESP_CPU_CSR_TDATA3      0x7A3
#define ESP_CPU_CSR_TCONTROL    0x7A5

#define ESP_CPU_CSR_PCER_U      0x800
#define ESP_CPU_CSR_PCMR_U      0x801
#define ESP_CPU_CSR_MCYCLE_U    0x802

#define ESP_CPU_CSR_GPIO_OEN    0x803
#define ESP_CPU_CSR_GPIO_IN     0x804
#define ESP_CPU_CSR_GPIO_OUT    0x805

static RISCVException esp_cpu_csr_predicate(CPURISCVState *env, int csrno)
{
    return RISCV_EXCP_NONE;
}

static uint64_t esp_cpu_get_cycles(ESPCPUCycleCounter *cc)
{
    /* Simulate MCYCLE using elapsed virtual time. */
    /* Calculate the time elapsed between now and the previous call */
    uint64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    uint64_t diff = 0;

    /* If we are not in the first call, calculate the difference */
    if (cc->former_time != 0) {
        /*
         * The divider is in picoseconds for precision. Accumulate elapsed
         * cycles so changing CPU frequency does not move the count backward.
         */
        assert(cc->divider != 0);
        const uint64_t num = (now - cc->former_time) * 1000 +
                             cc->former_rem_cycles;
        diff = num / cc->divider;
        /* Carry fractional cycles forward to the next read. */
        cc->former_rem_cycles = num % cc->divider;
    }
    cc->former_time = now;
    cc->cycles += diff;
    return cc->cycles;
}

void esp_cpu_set_cycle_period(EspRISCVCPU *cpu, uint32_t period_ps)
{
    ESPCPUCycleCounter *counters[] = { &cpu->cc_machine, &cpu->cc_user };

    for (int i = 0; i < ARRAY_SIZE(counters); i++) {
        ESPCPUCycleCounter *cc = counters[i];

        /* Finish the old epoch and preserve the fraction of a cycle. */
        esp_cpu_get_cycles(cc);
        cc->former_rem_cycles = cc->former_rem_cycles * period_ps / cc->divider;
        cc->divider = period_ps;
    }
    cpu->parent_obj.cycle_ps = period_ps;
}

/**
 * Convert the given environment to an ESP CPU.
 * The environment is the field part of RISCVCPU, so retrieve the RISCVCPU address.
 * In fact, RISCVCPU is extended as EspRISCVCPU, we can then cast it safely.
 */
static EspRISCVCPU *esp_cpu_riscv_to_cpu(CPURISCVState *env)
{
    RISCVCPU *riscv = container_of(env, RISCVCPU, env);

    return ESP_CPU(riscv);
}

static RISCVException esp_cpu_csr_read(CPURISCVState *env, int csrno,
                                      target_ulong *ret_value)
{
    EspRISCVCPU *s = esp_cpu_riscv_to_cpu(env);

    if (csrno == ESP_CPU_CSR_MCYCLE_U) {
        *ret_value = esp_cpu_get_cycles(&s->cc_user);
    } else if (csrno == ESP_CPU_CSR_MCYCLE_M) {
        *ret_value = esp_cpu_get_cycles(&s->cc_machine);
    } else {
        *ret_value = 0;
    }
    return RISCV_EXCP_NONE;
}

static RISCVException esp_cpu_csr_write(CPURISCVState *env, int csrno,
                                       target_ulong new_value, uintptr_t ra)
{
    EspRISCVCPU *s = esp_cpu_riscv_to_cpu(env);

    if (s->parent_obj.cycle_ps &&
        (csrno == ESP_CPU_CSR_MCYCLE_U || csrno == ESP_CPU_CSR_MCYCLE_M)) {
        ESPCPUCycleCounter *cc = csrno == ESP_CPU_CSR_MCYCLE_U ?
                                 &s->cc_user : &s->cc_machine;

        cc->former_time = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        cc->former_rem_cycles = 0;
    }
    if (csrno == ESP_CPU_CSR_MCYCLE_U) {
        s->cc_user.cycles = new_value;
    } else if (csrno == ESP_CPU_CSR_MCYCLE_M) {
        s->cc_machine.cycles = new_value;
    } else if (csrno >= ESP_CPU_CSR_TSELECT && csrno <= ESP_CPU_CSR_TCONTROL) {
        /* Nothing special to do here */
    }

    return RISCV_EXCP_NONE;
}

static const riscv_csr_operations esp_cpu_csr_ops = {
    .predicate = esp_cpu_csr_predicate,
    .read = esp_cpu_csr_read,
    .write = esp_cpu_csr_write
};

/**
 * Custom mie CSR operations for SOCs (ESP32-C6 and successors) that repurpose
 * the standard RISC-V mie CSR (0x304) as a per-line external-interrupt enable
 * bitmap (MXIE).  Per the ESP32-C6 TRM §1.5.2 (Reg 1.8) and §1.6.2:
 *
 *   - The four CLINT enables stay at their classic positions: USIE bit 0,
 *     MSIE bit 3, UTIE bit 4, MTIE bit 7.
 *   - Bits 1:2, 5:6, 8:31 are MXIE[N] — per-line enables for the 28 external
 *     CPU interrupts.  There is NO standard MEIE; bit 11 is just MXIE[11].
 *   - An external interrupt fires only when *both* the matching MXIE bit in
 *     mie AND the bit in PLIC_MXINT_ENABLE_REG are set ("further needs to be
 *     unmasked at core level by setting the corresponding bit in mie CSR").
 *
 * This override stores writes into `cpu->mie_enabled` (the model's view of
 * the silicon mie register) and notifies the intmatrix so it can refresh per
 * line gating.  We *also* mirror the four standard CLINT bits into the
 * underlying `env->mie` (and force bit 11 / MEIE on) so the parent QEMU
 * RISC-V dispatcher — which still interprets `env->mie` with the architected
 * layout — has consistent state for CLINT interrupts and accepts external
 * IRQs that our intmatrix has already gated via `mie_enabled`.  The MXIE
 * bits are deliberately kept out of `env->mie` because their meaning
 * diverges from the RISC-V standard at those positions (e.g. bit 1 is
 * MXIE[1] on the C6 but SSIE in the standard, bit 11 is MXIE[11] but MEIE
 * in the standard, etc.).
 */
#define ESP_CPU_MIE_CLINT_MASK \
    (BIT(0) /* USIE */ | BIT(3) /* MSIE */ | BIT(4) /* UTIE */ | BIT(7) /* MTIE */)

static RISCVException esp_cpu_mie_csr_read(CPURISCVState *env, int csrno,
                                        target_ulong *ret_value)
{
    EspRISCVCPU *s = esp_cpu_riscv_to_cpu(env);
    *ret_value = s->mie_enabled;
    return RISCV_EXCP_NONE;
}

static RISCVException esp_cpu_mie_csr_write(CPURISCVState *env, int csrno,
                                          target_ulong new_value,
                                          uintptr_t ra)
{
    EspRISCVCPU *s = esp_cpu_riscv_to_cpu(env);
    s->mie_enabled = (uint32_t) new_value;
    /* Only the standard CLINT bits propagate into env->mie; the rest
     * (MXIE per-line enables on the C6) live solely in mie_enabled and
     * are honoured by the intmatrix.  MEIE (bit 11) is forced on so the
     * parent dispatcher's `mie & mip` check accepts external IRQs that
     * the intmatrix has already validated. */
    env->mie &= ~ESP_CPU_MIE_CLINT_MASK;
    env->mie |= (new_value & ESP_CPU_MIE_CLINT_MASK) | MIP_MEIP;
    if (s->mie_changed_cb) {
        s->mie_changed_cb(s->mie_changed_opaque);
    }
    return RISCV_EXCP_NONE;
}

static const riscv_csr_operations esp_cpu_mie_csr_ops = {
    .predicate = esp_cpu_csr_predicate,
    .read = esp_cpu_mie_csr_read,
    .write = esp_cpu_mie_csr_write,
};

void esp_cpu_set_mie_changed_cb(EspRISCVCPU *cpu,
                              void (*cb)(void *opaque),
                              void *opaque)
{
    cpu->mie_changed_cb = cb;
    cpu->mie_changed_opaque = opaque;
}

static void esp_cpu_update_parent_irq(EspRISCVCPU *cpu)
{
    if (cpu->irq_lines != 0) {
        qemu_irq_raise(cpu->parent_irq);
    } else {
        qemu_irq_lower(cpu->parent_irq);
    }
}

/**
 * Function called when an interrupt is incoming.
 */
static void esp_cpu_irq_handler(void *opaque, int n, int level)
{
    EspRISCVCPU *cpu = (EspRISCVCPU *)opaque;

    /* Lines go from 1 to 31 included */
    assert(n <= ESP_CPU_INT_LINES);

    if (n == 0) {
        return;
    }

    if (level != 0) {
        SET_BIT(cpu->irq_lines, n);
    } else {
        CLEAR_BIT(cpu->irq_lines, n);
    }

    esp_cpu_update_parent_irq(cpu);
}

static uint32_t esp_cpu_select_irq_cause(EspRISCVCPU *cpu)
{
    for (uint32_t i = 1; i <= ESP_CPU_INT_LINES; i++) {
        if (BIT_SET(cpu->irq_lines, i)) {
            return i;
        }
    }

    return 0;
}

/**
 * On ESP32-C6 the MIE CSR is repurposed as a per-line enable bitmask, so the
 * standard RISC-V MIE.MEIE bit (11) is never set.  The default has_work /
 * cpu_exec_halt check (mip & mie) would therefore fail, causing WFI to
 * never wake even when an external interrupt is pending.
 */
static bool esp_cpu_has_work(CPUState *cs)
{
    EspRISCVCPU *cpu = ESP_CPU(cs);

    if (cpu->irq_lines != 0 || (cs->interrupt_request & CPU_INTERRUPT_HARD)) {
        return true;
    }

    EspRISCVCPUClass *klass = ESP_CPU_GET_CLASS(cpu);
    return klass->parent_has_work(cs);
}

/**
 * TCG operation called when the CPU has to actually jump to the interrupt handler.
 */
static bool esp_cpu_exec_interrupt(CPUState *cs, int interrupt_request)
{
    /* We could re-implement the whole interrupt process from here.
     * The simplest solution however is to call the parent's implementation and
     * replace the most important part for us: the mcause. */
    EspRISCVCPU *cpu = ESP_CPU(cs);
    EspRISCVCPUClass *klass = ESP_CPU_GET_CLASS(cpu);
    const uint32_t cause = esp_cpu_select_irq_cause(cpu);

    if (cause == 0) {
        return false;
    }

    /*
     * Bridge our intmatrix-gated model to the parent RISC-V dispatcher's
     * `mie & mip` check on IRQ_M_EXT.
     *
     * On the ESP32-C3, mie keeps its standard layout and the C3 intmatrix
     * preloads MEIE in env->mie at reset; the parent's check therefore
     * succeeds without any further help from us, and respecting whatever
     * the guest later writes to mie keeps standard masking semantics.
     *
     * On the ESP32-C6, mie is repurposed as a per-line MXIE bitmap so the
     * standard MEIE meaning is gone.  Our esp_cpu_mie_csr_write already
     * keeps env->mie's bit 11 set after every guest write, but during the
     * narrow window between the stock RISC-V cpu_reset (which clears
     * env->mie) and the first guest mie write, env->mie can be 0.  Force
     * MEIE here as a safety net so any IRQ the intmatrix raises during
     * that window is still delivered.
     */
    CPURISCVState *env = &cpu->parent_obj.env;
    target_ulong saved_mie = 0;
    if (cpu->mie_as_bitmap) {
        saved_mie = env->mie;
        env->mie |= MIP_MEIP;
    }

    const bool accepted = klass->parent_exec_interrupt(cs, interrupt_request);

    if (cpu->mie_as_bitmap) {
        env->mie = saved_mie;
    }

    if (accepted) {
        const bool vectored = (env->mtvec & 3) == 1;

        /* Update the mcause and the relevant PC */
        env->mcause = RISCV_EXCP_INT_FLAG | cause;

        /* Recalculate the PC thanks to the cause */
        env->pc = (env->mtvec >> 2 << 2) + (vectored ? cause * 4 : 0);
    }

    /* Similarly, make sure the parent IRQ reflects the current state */
    return accepted;
}

static void esp_cpu_reset_hold(Object *obj, ResetType type)
{
    EspRISCVCPU *cpu = ESP_CPU(obj);
    EspRISCVCPUClass *klass = ESP_CPU_GET_CLASS(obj);

    if (klass->parent_phases.hold) {
        klass->parent_phases.hold(obj, type);
    }
    if (cpu->parent_obj.cycle_ps) {
        cpu->parent_obj.cycle_remainder_ps = 0;
        cpu->cc_user = cpu->cc_machine = (ESPCPUCycleCounter) {
            .divider = cpu->parent_obj.cycle_ps,
        };
    }
    cpu->irq_lines = 0;
    cpu->mie_enabled = 0;
    qemu_irq_lower(cpu->parent_irq);
}

static void esp_cpu_realize(DeviceState *dev, Error **errp)
{
    EspRISCVCPU *espcpu = ESP_CPU(dev);
    EspRISCVCPUClass *klass = ESP_CPU_GET_CLASS(dev);
    Error *local_err = NULL;

    espcpu->parent_obj.env.mhartid = espcpu->hartid_base;

    klass->parent_realize(dev, &local_err);
    if (local_err) {
        error_propagate(errp, local_err);
        return;
    }

    if (riscv_cpu_claim_interrupts(&espcpu->parent_obj, MIP_MEIP) < 0) {
        error_setg(errp, "MIP_MEIP already claimed");
        return;
    }

    /* PMA (Physical Memory Attribute) CSRs: Espressif extension used by the
     * ESP32-C6 (and later) IDF startup code to configure memory region access
     * permissions.  Only register them when the SOC is known to support PMA,
     * since the ESP32-C3 also uses this `esp_cpu` implementation but doesn't
     * implement PMA in hardware.
     * pmacfg0-15 at 0xBC0-0xBCF, pmaaddr0-15 at 0xBD0-0xBDF */
    if (espcpu->has_pma) {
        for (int i = 0xBC0; i <= 0xBDF; i++) {
            riscv_set_csr_ops(i, &esp_cpu_csr_ops);
        }
    }

    /* On SOCs that repurpose mie as a per-line external-interrupt enable
     * bitmap (ESP32-C6 and later), install our custom mie CSR ops.  Done
     * here in realize (not init) so the C3, which uses the same EspRISCVCPU
     * type but with mie_as_bitmap=false, retains the stock RISC-V semantics
     * for mie.MEIE. */
    if (espcpu->mie_as_bitmap) {
        riscv_set_csr_ops(CSR_MIE, &esp_cpu_mie_csr_ops);
    }

    /* CPUs have no parent bus to propagate system reset to them. */
    qemu_register_resettable(OBJECT(dev));
}

static void esp_cpu_unrealize(DeviceState *dev)
{
    EspRISCVCPUClass *klass = ESP_CPU_GET_CLASS(dev);

    qemu_unregister_resettable(OBJECT(dev));
    klass->parent_unrealize(dev);
}

static void esp_cpu_init(Object *obj)
{
    EspRISCVCPU *s = ESP_CPU(obj);
    RISCVCPU *cpu = RISCV_CPU(obj);

    /* The dynamic parent's TCG property setup installs generic MISA defaults. */
    riscv_cpu_set_misa_ext(&cpu->env, RVI | RVM | RVC);
    /* Zawrs depends on the A extension, which is absent on C3. */
    cpu->cfg.ext_zawrs = false;
    /* Zfa depends on the F extension, which is absent on C3. */
    cpu->cfg.ext_zfa = false;

    /* Initialize the IRQ lines */
    qdev_init_gpio_in_named_with_opaque(DEVICE(s),
                                       esp_cpu_irq_handler, s,
                                       ESP_CPU_IRQ_LINES_NAME,
                                       ESP_CPU_INT_LINES + 1);

    /* Notify the parent CPU of pending external interrupts on this line. */
    s->parent_irq = qdev_get_gpio_in(DEVICE(s), IRQ_M_EXT);

    /* Set the user operations: ESP32-C3/C6 ROMs write to User Trap Setup CSRs
     * (ustatus, uie, utvec) and User Trap Handling CSRs during early boot.
     * Register all of them so they don't trigger illegal instruction exceptions. */
    riscv_set_csr_ops(CSR_USTATUS, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_UIE, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_UTVEC, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_USCRATCH, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_UEPC, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_UCAUSE, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_UTVAL, &esp_cpu_csr_ops);
    riscv_set_csr_ops(CSR_UIP, &esp_cpu_csr_ops);

    /* Override debug CSRs as they are not all supported by QEMU's RISC-V core */
    for (int i = ESP_CPU_CSR_TSELECT; i <= ESP_CPU_CSR_TCONTROL; i++) {
        riscv_set_csr_ops(i, &esp_cpu_csr_ops);
    }

    /* Register all non-standard Control and Status registers */
    riscv_set_csr_ops(ESP_CPU_CSR_PCER_M, &esp_cpu_csr_ops);
    riscv_set_csr_ops(ESP_CPU_CSR_PCMR_M, &esp_cpu_csr_ops);
    riscv_set_csr_ops(ESP_CPU_CSR_MCYCLE_M, &esp_cpu_csr_ops);

    riscv_set_csr_ops(ESP_CPU_CSR_PCER_U, &esp_cpu_csr_ops);
    riscv_set_csr_ops(ESP_CPU_CSR_PCMR_U, &esp_cpu_csr_ops);
    riscv_set_csr_ops(ESP_CPU_CSR_MCYCLE_U, &esp_cpu_csr_ops);

    s->cc_machine = (ESPCPUCycleCounter) {
        .divider = 6250,   /* 6.25ns per instruction at 160MHz. */
    };
    s->cc_user = (ESPCPUCycleCounter) {
        .divider = 6250,   /* 6.25ns per instruction at 160MHz. */
    };
}

static const Property riscv_harts_props[] = {
    DEFINE_PROP_UINT32("hartid-base", EspRISCVCPU, hartid_base, 0),
    DEFINE_PROP_BOOL("has-pma", EspRISCVCPU, has_pma, false),
    DEFINE_PROP_BOOL("mie-as-bitmap", EspRISCVCPU, mie_as_bitmap, false),
};

static void esp_cpu_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    CPUClass *cc = CPU_CLASS(klass);
    EspRISCVCPUClass *cpuclass = ESP_CPU_CLASS(klass);

    device_class_set_props(dc, riscv_harts_props);
    /* Save the parent realize function in order to be able to call it later */
    device_class_set_parent_realize(dc, esp_cpu_realize,
                                    &cpuclass->parent_realize);
    device_class_set_parent_unrealize(dc, esp_cpu_unrealize,
                                      &cpuclass->parent_unrealize);

    /* Override has_work so the CPU can wake from WFI with our custom
     * interrupt mechanism (MIE CSR is repurposed on C6). */
    cpuclass->sysemu_ops = *cc->sysemu_ops;
    cpuclass->parent_has_work = cpuclass->sysemu_ops.has_work;
    cpuclass->sysemu_ops.has_work = esp_cpu_has_work;
    cc->sysemu_ops = &cpuclass->sysemu_ops;

    cpuclass->tcg_ops = *cc->tcg_ops;
    cpuclass->parent_exec_interrupt = cpuclass->tcg_ops.cpu_exec_interrupt;
    cpuclass->tcg_ops.cpu_exec_interrupt = esp_cpu_exec_interrupt;
    cpuclass->tcg_ops.cpu_exec_halt = esp_cpu_has_work;
    cc->tcg_ops = &cpuclass->tcg_ops;

    resettable_class_set_parent_phases(RESETTABLE_CLASS(klass), NULL,
                                       esp_cpu_reset_hold, NULL,
                                       &cpuclass->parent_phases);
}

static const TypeInfo esp_cpu_info = {
    .name = TYPE_ESP_RISCV_CPU,
    .parent = TYPE_RISCV_CPU_BASE32,
    .instance_size = sizeof(EspRISCVCPU),
    .instance_align = __alignof__(EspRISCVCPU),
    .instance_init = esp_cpu_init,
    .class_size = sizeof(EspRISCVCPUClass),
    .class_init = esp_cpu_class_init,
    .class_data = &(const RISCVCPUDef) {
        .misa_ext = RVI | RVM | RVC,
        .priv_spec = RISCV_PROFILE_ATTR_UNUSED,
        .vext_spec = RISCV_PROFILE_ATTR_UNUSED,
        .cfg.max_satp_mode = -1,
    },
};

static void esp_cpu_register_type(void)
{
    type_register_static(&esp_cpu_info);
}

type_init(esp_cpu_register_type)
