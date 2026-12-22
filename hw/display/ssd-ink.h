/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef HW_DISPLAY_SSD_INK_H
#define HW_DISPLAY_SSD_INK_H

/*
 * Integrate one pixel selector's signed pulses once at LUT upload. At the
 * white or black rail, further drive in the same direction is lost. Thus
 * a clearing pulse followed by a short reverse pulse sets a reproducible
 * gray even when the prior page is unknown. A pulse and its inverse that
 * don't clear the panel compensate each other.
 *
 * Use 42 units for a full swing, divisible by three shade steps and by
 * the estimated six, seven and fourteen frame swings of the two panels.
 */
#define SSD_SWING 42

typedef struct SsdInk {
    int net, low, high;
} SsdInk;

static inline void ssd_ink_drive(SsdInk *ink, int pulse)
{
    ink->net += pulse;
    ink->low = MIN(MAX(ink->low + pulse, 0), SSD_SWING);
    ink->high = MIN(MAX(ink->high + pulse, 0), SSD_SWING);
}

static inline void ssd_ink_levels(SsdInk ink, uint8_t levels[4])
{
    for (int i = 0; i < 4; i++) {
        int pos = i * (SSD_SWING / 3) + ink.net;

        if (ink.net || ink.low == ink.high) {
            pos = MIN(MAX(pos, ink.low), ink.high);
        }
        levels[i] = (pos * 3 + SSD_SWING / 2) / SSD_SWING;
    }
}

#endif
