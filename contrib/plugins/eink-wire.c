/*
 * MIT License
 *
 * Copyright (c) 2025 CrossPoint Reader organization
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */
/* Trace GPIO-selected panel transfers on the ESP32-C3 and S3 GPSPI2 bus. */
#include <glib.h>
#include <qemu-plugin.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
// SPI2 MOSI_DLEN holds the transfer length minus one. USR launches the FIFO.
enum {
    GPIO_OUT = 0x60004004,
    GPIO_SET = 0x60004008,
    GPIO_CLEAR = 0x6000400c,
    GPIO_ENABLE = 0x60004020,
    GPIO_ENABLE_SET = 0x60004024,
    GPIO_ENABLE_CLEAR = 0x60004028,
    SPI_CMD = 0x60024000,
    SPI_DLEN = 0x6002401c,
    SPI_DMA_CONF = 0x60024030,
    SPI_FIFO_FIRST = 0x60024098,
    SPI_FIFO_LAST = 0x600240d4,
    CMD_USR = 1u << 24,
};
static uint32_t panel_cs, panel_dc, sd_cs, reset_pc;
static GMutex lock;
static FILE *trace;
static GChecksum *digest;
static uint32_t out, enable, fifo[16], bits, dma;
static uint64_t length;
static GString *commands;
static GByteArray *cmd_value;
static gboolean active, pending, invalid;
static unsigned fresh_words;

static void reject(const char *reason)
{
    fprintf(trace, "INVALID %s\n", reason);
    fflush(trace);
    invalid = TRUE;
}

// The ISR can refill or release CS before the guest polls CMD. Reading CMD on
// this model is side-effect free and USR clears only after SSI delivery.
static gboolean completed(const char *busy_reason)
{
    if (!pending) {
        return TRUE;
    }
    if (qemu_plugin_read_memory_hwaddr(SPI_CMD, cmd_value, 4) !=
        QEMU_PLUGIN_HWADDR_OPERATION_OK) {
        reject("cannot read SPI completion");
        return FALSE;
    }
    if (cmd_value->data[3] & (CMD_USR >> 24)) {
        if (busy_reason) {
            reject(busy_reason);
        }
        return FALSE;
    }
    pending = FALSE;
    return TRUE;
}

static void transfer(void)
{
    uint32_t gpio = out | ~enable;
    if (dma || bits == 0 || bits > 512 || bits % 8 || (sd_cs && !(gpio & sd_cs))) {
        reject("unsupported SPI transfer");
        return;
    }
    unsigned required = (1u << ((bits + 31) / 32)) - 1;
    if ((fresh_words & required) != required) {
        reject("stale FIFO word");
        return;
    }
    const uint8_t dc = (gpio & panel_dc) != 0;
    uint8_t tagged[128];
    for (unsigned i = 0; i < bits / 8; ++i) {
        tagged[2 * i] = dc;
        tagged[2 * i + 1] = fifo[i / 4] >> (8 * (i % 4));
        if (!dc) {
            g_string_append_printf(commands, "%02x", tagged[2 * i + 1]);
        }
    }
    g_checksum_update(digest, tagged, 2 * (bits / 8));
    length += bits / 8;
}

static void access_spi(unsigned cpu, qemu_plugin_meminfo_t info, uint64_t addr,
                       void *arg)
{
    if ((addr < GPIO_OUT || addr >= GPIO_ENABLE_CLEAR + 4) &&
        (addr < SPI_CMD || addr >= SPI_FIFO_LAST + 4)) {
        return;
    }
    g_autoptr(GMutexLocker) guard = g_mutex_locker_new(&lock);
    if (invalid) {
        return;
    }
    // The polled path already supplies the result of the authoritative CMD read.
    if (!qemu_plugin_mem_is_store(info)) {
        if (addr == SPI_CMD && qemu_plugin_mem_size_shift(info) == 2 &&
            !(qemu_plugin_mem_get_value(info).data.u32 & CMD_USR)) {
            pending = FALSE;
        }
        return;
    }
    if (addr % 4 || qemu_plugin_mem_size_shift(info) != 2) {
        reject("unsupported MMIO write width");
        return;
    }
    uint32_t previous = out | ~enable;
    uint32_t v = qemu_plugin_mem_get_value(info).data.u32;
    switch (addr) {
    case GPIO_OUT:
        out = v;
        break;
    case GPIO_SET:
        out |= v;
        break;
    case GPIO_CLEAR:
        out &= ~v;
        break;
    case GPIO_ENABLE:
        enable = v;
        break;
    case GPIO_ENABLE_SET:
        enable |= v;
        break;
    case GPIO_ENABLE_CLEAR:
        enable &= ~v;
        break;
    case SPI_DLEN:
        bits = 1 + (v & 0x3ffff);
        return;
    case SPI_DMA_CONF:
        if (active && (v & (3u << 27)) != dma &&
            !completed("DMA configuration changed during transfer")) {
            return;
        }
        dma = v & (3u << 27);
        return;
    case SPI_CMD:
        if (v & CMD_USR) {
            if (active && pending) {
                reject("launch before completion");
                return;
            }
            if (active) {
                transfer();
            }
            pending = TRUE;
            // GPSPI replaces transmitted FIFO bytes with received bytes on completion.
            fresh_words = 0;
        }
        return;
    default:
        if (addr >= SPI_FIFO_FIRST && addr <= SPI_FIFO_LAST) {
            unsigned word = (addr - SPI_FIFO_FIRST) / 4;
            fifo[word] = v;
            if (completed(active ? "FIFO refill before completion" : NULL)) {
                fresh_words |= 1u << word;
            }
        }
        return;
    }
    // The GPIO model pulls disabled outputs high.
    uint32_t gpio = out | ~enable;
    gboolean selected = !(gpio & panel_cs);
    if ((selected || active) && ((gpio ^ previous) & (panel_cs | panel_dc | sd_cs)) &&
        !completed("GPIO changed before completion")) {
        return;
    }
    if (selected == active) {
        return;
    }
    active = selected;
    if (selected) {
        g_checksum_reset(digest);
        length = 0;
        g_string_truncate(commands, 0);
    } else {
        fprintf(trace, "%s %" G_GUINT64_FORMAT " %s\n",
                commands->len ? commands->str : "-", length,
                g_checksum_get_string(digest));
    }
}

static gboolean read_register(uint32_t addr, uint32_t *value)
{
    if (qemu_plugin_read_memory_hwaddr(addr, cmd_value, 4) !=
        QEMU_PLUGIN_HWADDR_OPERATION_OK) {
        return FALSE;
    }
    *value = cmd_value->data[0] | cmd_value->data[1] << 8 |
             cmd_value->data[2] << 16 | (uint32_t)cmd_value->data[3] << 24;
    return TRUE;
}

// A reset of the CPU alone leaves GPIO and GPSPI2 as they were, so take the
// state from the registers rather than assuming their reset values.
static void reset(unsigned cpu, void *arg)
{
    uint32_t dlen, dma_conf;

    if (cpu != 0) {
        return;
    }
    g_autoptr(GMutexLocker) guard = g_mutex_locker_new(&lock);
    if (invalid) {
        return;
    }
    if (active) {
        fputs("INCOMPLETE\n", trace);
    }
    fputs("RESET\n", trace);
    pending = FALSE;
    fresh_words = 0;
    memset(fifo, 0, sizeof(fifo));
    if (!read_register(GPIO_OUT, &out) || !read_register(GPIO_ENABLE, &enable) ||
        !read_register(SPI_DLEN, &dlen) || !read_register(SPI_DMA_CONF, &dma_conf)) {
        reject("cannot read peripheral state after reset");
        return;
    }
    bits = 1 + (dlen & 0x3ffff);
    dma = dma_conf & (3u << 27);
    active = !((out | ~enable) & panel_cs);
    if (active) {
        g_checksum_reset(digest);
        length = 0;
        g_string_truncate(commands, 0);
    }
}

static void translate(struct qemu_plugin_tb *tb, void *arg)
{
    for (size_t i = 0; i < qemu_plugin_tb_n_insns(tb); ++i) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
        if (qemu_plugin_insn_vaddr(insn) == reset_pc) {
            qemu_plugin_register_vcpu_insn_exec_cb(insn, reset, QEMU_PLUGIN_CB_NO_REGS,
                                                   NULL);
        }
        qemu_plugin_register_vcpu_mem_cb(insn, access_spi, QEMU_PLUGIN_CB_NO_REGS,
                                         QEMU_PLUGIN_MEM_RW, NULL);
    }
}

static void finish(void *arg)
{
    fputs((active || invalid) ? "INCOMPLETE\n" : "END\n", trace);
    if (fclose(trace)) {
        perror("eink-wire: close");
    }
    g_checksum_free(digest);
    g_byte_array_unref(cmd_value);
    g_string_free(commands, TRUE);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *host,
                                           int argc, char **argv)
{
    if (!host->system_emulation || argc != 1 || !g_str_has_prefix(argv[0], "out=") ||
        !argv[0][4]) {
        fprintf(stderr,
                "eink-wire: expected a supported system machine and out=FILE\n");
        return -1;
    }
    if (!strcmp(host->target_name, "riscv32")) {
        panel_cs = 1u << 21;
        panel_dc = 1u << 4;
        sd_cs = 1u << 12;
        reset_pc = 0x40000000;
    } else if (!strcmp(host->target_name, "xtensa")) {
        panel_cs = 1u << 13;
        panel_dc = 1u << 18;
        reset_pc = 0x40000400;
    } else {
        fprintf(stderr, "eink-wire: unsupported target %s\n", host->target_name);
        return -1;
    }
    trace = fopen(argv[0] + 4, "w");
    if (!trace) {
        perror(argv[0] + 4);
        return -1;
    }
    cmd_value = g_byte_array_sized_new(4);
    commands = g_string_new(NULL);
    digest = g_checksum_new(G_CHECKSUM_SHA256);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translate, NULL);
    qemu_plugin_register_atexit_cb(id, finish, NULL);
    return 0;
}
