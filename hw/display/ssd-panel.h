/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef HW_DISPLAY_SSD_PANEL_H
#define HW_DISPLAY_SSD_PANEL_H

#include "ui/console.h"
#include "ui/pixel_ops.h"

static inline void ssd_panel_draw(QemuConsole *con, bool portrait,
                                  const uint8_t *shown, int width, int height)
{
    static const uint8_t shade[4] = { 0x10, 0x60, 0xa8, 0xf0 };
    DisplaySurface *surface = qemu_console_surface(con);
    uint32_t *d = (uint32_t *)surface_data(surface);
    int stride = surface_stride(surface) / 4;

    for (int y = 0; y < height; y++) {
        for (int x = 0; x < width; x++) {
            uint8_t byte = shown[(y * width + x) / 4];
            uint8_t g = shade[(byte >> (6 - 2 * (x % 4))) & 3];
            int dx = portrait ? height - 1 - y : x;
            int dy = portrait ? x : y;

            d[dy * stride + dx] = rgb_to_pixel32(g, g, g);
        }
    }
    qemu_console_update(con, 0, 0,
                        surface_width(surface), surface_height(surface));
}

#endif
