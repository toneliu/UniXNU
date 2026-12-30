/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* OnePlus Pad 3 Pro (OPD2513 / SM8850P) NT36536 touch board constants and coordinate transform.
 * All addresses verified from UniXNU-iceland/package/touch/IcelandTouchBoard.h:
 *   - APSS TLMM bank MUST be 0x0F100000 (0x0F000000..0x0F0FFFFF is TZ/XPU protected!)
 *   - QUP4 SE0 SPI pins: MISO=48, MOSI=49, CLK=50, CS=51, IRQ=158
 *   - Panel logical active: 3392 x 2400 (landscape); NT36536 reports portrait 10x coords 0..23999 x 0..33919.
 */
#ifndef ICELAND_TOUCH_COORD_H_
#define ICELAND_TOUCH_COORD_H_

#define ICELAND_TOUCH_TLMM_BASE    0x0F100000ULL
#define ICELAND_TOUCH_GPIO_MISO    48U
#define ICELAND_TOUCH_GPIO_MOSI    49U
#define ICELAND_TOUCH_GPIO_CLK     50U
#define ICELAND_TOUCH_GPIO_CS      51U
#define ICELAND_TOUCH_GPIO_IRQ     158U
#define ICELAND_TOUCH_SPI_MAX_HZ   4000000U

#define ICELAND_PANEL_WIDTH        3392U
#define ICELAND_PANEL_HEIGHT       2400U
#define ICELAND_RAW_X_MAX          24000U /* portrait short edge (maps to landscape Y) */
#define ICELAND_RAW_Y_MAX          33920U /* portrait long edge  (maps to landscape X) */

/* Convert NT36536 native portrait 10x sub-pixel coordinates to landscape display pixels. */
static inline void iceland_touch_to_landscape(
  unsigned  raw_x,
  unsigned  raw_y,
  unsigned *out_x,
  unsigned *out_y
) {
  if (raw_x >= ICELAND_RAW_X_MAX) {
    raw_x = ICELAND_RAW_X_MAX - 1U;
  }
  if (raw_y >= ICELAND_RAW_Y_MAX) {
    raw_y = ICELAND_RAW_Y_MAX - 1U;
  }
  /* Rotate portrait (X=short, Y=long) -> landscape (X=long, Y=short) */
  unsigned lx = (raw_y * ICELAND_PANEL_WIDTH) / ICELAND_RAW_Y_MAX;
  unsigned ly = ((ICELAND_RAW_X_MAX - 1U - raw_x) * ICELAND_PANEL_HEIGHT) / ICELAND_RAW_X_MAX;
  if (lx >= ICELAND_PANEL_WIDTH) {
    lx = ICELAND_PANEL_WIDTH - 1U;
  }
  if (ly >= ICELAND_PANEL_HEIGHT) {
    ly = ICELAND_PANEL_HEIGHT - 1U;
  }
  if (out_x) {
    *out_x = lx;
  }
  if (out_y) {
    *out_y = ly;
  }
}

#endif /* ICELAND_TOUCH_COORD_H_ */
