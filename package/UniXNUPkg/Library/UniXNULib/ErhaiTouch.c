// SPDX-License-Identifier: BSD-2-Clause-Patent
// OnePlus Pad 3 Pro (OPD2513 / SM8850P) NT36536 UEFI boot menu touch driver (Phase 1B).
//
// Safety invariants:
//   - ZERO proprietary firmware is embedded in Git. At runtime, looks for
//     \EFI\UniXNU\Firmware\FW_NT36536_HUAXING.img on mounted volumes; if absent or
//     invalid, NEVER touches TLMM pins and returns NULL (key-only fallback).
//   - Uses verified APSS TLMM base 0x0F100000 (0x0F000000..0x0F0FFFFF is TZ/XPU protected!).
//   - Restores all 5 GPIO pin registers on failure or ErhaiTouchRelease().
#include "Internal.h"
#include "IcelandNvtProtocol.h"
#include "IcelandTouchCoord.h"

static inline void touch_delay_us(unsigned us) { gBS->Stall(us); }
static inline void touch_sleep_ms(unsigned ms) { gBS->Stall((UINTN)ms * 1000U); }

#include "TouchSpiTlmm.h"

#define PIN_IRQ               4U
#define PIN_COUNT             5U
#define INTR_CFG_OWNED        0x9fU
#define INTR_CFG_FALLING      0x1aU
#define ICELAND_TOUCH_FW_PATH L"\\EFI\\UniXNU\\Firmware\\FW_NT36536_HUAXING.img"

STATIC struct {
  volatile uint32_t *Regs;
  UINT32             Control, Output, Intr;
} mPins[PIN_COUNT];

STATIC struct touch_spi            mSpi;
STATIC struct nvt_bus              mBus;
STATIC struct nvt_chip             mChip;
STATIC struct nvt_fw               mFw;
STATIC VOID                       *mFwBuf;
STATIC UINTN                       mFwSize;
STATIC UINT8                       mScratch[NVT_TRANSFER_LEN + 16U];
STATIC UINT8                       mRxBuf[NVT_READ_MAX + 16U];
STATIC BOOLEAN                     mTried, mReady, mClaimed;
STATIC BOOLEAN                     mDown, mChanged;
STATIC EFI_ABSOLUTE_POINTER_STATE  mState;

STATIC UINT64 ReadCntFrq (VOID) {
  UINT64 Freq = 0;
  __asm__ volatile ("mrs %0, cntfrq_el0" : "=r" (Freq));
  return (Freq != 0ULL) ? Freq : 19200000ULL;
}

STATIC UINT64 ReadCntPct (VOID) {
  UINT64 Val = 0;
  __asm__ volatile ("isb\n\tmrs %0, cntpct_el0" : "=r" (Val));
  return Val;
}

STATIC int BitBangXfer (VOID *Ctx, CONST uint8_t *Tx, uint8_t *Rx, size_t Len) {
  (VOID)Ctx;
  if (!mClaimed || (Len == 0)) {
    return NVT_ERR_BUS;
  }
  struct touch_spi_levels Levels = { 0, 0, 0 };
  touch_spi_barrier (&mSpi);
  touch_spi_set (&mSpi, TOUCH_SPI_CS, 0);
  touch_spi_pace (&mSpi);
  for (size_t i = 0; i < Len; ++i) {
    uint8_t OutByte = (Tx != NULL) ? Tx[i] : 0U;
    uint8_t InByte  = touch_spi_exchange_byte (&mSpi, OutByte, &Levels);
    if (Rx != NULL) {
      Rx[i] = InByte;
    }
  }
  touch_spi_set (&mSpi, TOUCH_SPI_CS, 1);
  touch_spi_pace (&mSpi);
  return 0;
}

STATIC VOID BitBangDelayMs (VOID *Ctx, unsigned Ms) {
  (VOID)Ctx;
  gBS->Stall ((UINTN)Ms * 1000U);
}

STATIC VOID ClaimPins (VOID) {
  STATIC CONST UINT32 Gpio[PIN_COUNT] = {
    ICELAND_TOUCH_GPIO_MISO,
    ICELAND_TOUCH_GPIO_MOSI,
    ICELAND_TOUCH_GPIO_CLK,
    ICELAND_TOUCH_GPIO_CS,
    ICELAND_TOUCH_GPIO_IRQ
  };
  STATIC CONST UINT32 Drive[PIN_COUNT] = { 2U, 1U, 2U, 1U, 3U };

  for (UINTN i = 0; i < PIN_COUNT; ++i) {
    volatile uint32_t *Regs = (volatile uint32_t *)(UINTN)(ICELAND_TOUCH_TLMM_BASE + (UINT64)Gpio[i] * 0x1000ULL);
    mPins[i].Regs    = Regs;
    mPins[i].Control = Regs[0];
    mPins[i].Output  = Regs[1] & 2U;
    mPins[i].Intr    = Regs[2];
    Regs[0]          = touch_tlmm_gpio (mPins[i].Control, Drive[i], 0);
    if (i < PIN_IRQ) {
      mSpi.regs[i] = Regs;
    }
  }
  touch_spi_barrier (&mSpi);
  touch_spi_set (&mSpi, TOUCH_SPI_CS, 1);
  touch_spi_set (&mSpi, TOUCH_SPI_CLK, 0);
  touch_spi_set (&mSpi, TOUCH_SPI_MOSI, 0);
  touch_spi_barrier (&mSpi);
  for (UINTN i = TOUCH_SPI_CS; i > TOUCH_SPI_MISO; --i) {
    mPins[i].Regs[0] = touch_tlmm_gpio (mPins[i].Control, Drive[i], 1);
  }
  mPins[PIN_IRQ].Regs[2] = (mPins[PIN_IRQ].Intr & ~INTR_CFG_OWNED) | INTR_CFG_FALLING;
  mPins[PIN_IRQ].Regs[3] = 0;
  touch_spi_barrier (&mSpi);
  mClaimed = TRUE;
  mDown    = FALSE;
  mChanged = FALSE;
}

VOID ErhaiTouchRelease (VOID) {
  if (!mClaimed) {
    return;
  }
  mPins[PIN_IRQ].Regs[2] = mPins[PIN_IRQ].Intr;
  mPins[PIN_IRQ].Regs[3] = 0;
  for (UINTN i = 0; i < PIN_COUNT; ++i) {
    mPins[i].Regs[1] = mPins[i].Output;
    mPins[i].Regs[0] = mPins[i].Control;
  }
  touch_spi_barrier (&mSpi);
  mClaimed = FALSE;
}

STATIC VOID ReadReport (VOID) {
  if (!mClaimed || ((mPins[PIN_IRQ].Regs[3] & 1U) == 0U)) {
    return;
  }
  mPins[PIN_IRQ].Regs[3] = 0;
  touch_spi_barrier (&mSpi);

  struct nvt_finger Fingers[NVT_MAX_FINGERS];
  uint8_t           Raw[NVT_COORD_BUF_LEN];
  unsigned          Count = 0;
  if (nvt_read_coords_nt36536 (&mChip, Fingers, &Count, Raw) != 0) {
    return;
  }
  BOOLEAN Down = (Count > 0U);
  if (Down == mDown) {
    return;
  }
  mDown    = Down;
  mChanged = TRUE;
  if (Down) {
    unsigned Lx = 0, Ly = 0;
    iceland_touch_to_landscape (Fingers[0].x, Fingers[0].y, &Lx, &Ly);
    mState.CurrentX = (UINT64)Lx;
    mState.CurrentY = (UINT64)Ly;
  }
  mState.ActiveButtons = Down ? EFI_ABSP_TouchActive : 0;
}

STATIC VOID EFIAPI TouchWaitNotify (EFI_EVENT Event, VOID *Context) {
  (VOID)Context;
  if (!mChanged) {
    ReadReport ();
  }
  if (mChanged) {
    gBS->SignalEvent (Event);
  }
}

STATIC EFI_STATUS EFIAPI TouchGetState (EFI_ABSOLUTE_POINTER_PROTOCOL *This, EFI_ABSOLUTE_POINTER_STATE *State) {
  (VOID)This;
  if (!mChanged) {
    return EFI_NOT_READY;
  }
  *State   = mState;
  mChanged = FALSE;
  return EFI_SUCCESS;
}

STATIC EFI_STATUS EFIAPI TouchReset (EFI_ABSOLUTE_POINTER_PROTOCOL *This, BOOLEAN ExtendedVerification) {
  (VOID)This;
  (VOID)ExtendedVerification;
  ReadReport ();
  mChanged = FALSE;
  return EFI_SUCCESS;
}

STATIC EFI_ABSOLUTE_POINTER_MODE mMode = {
  .AbsoluteMaxX = ICELAND_PANEL_WIDTH - 1U,
  .AbsoluteMaxY = ICELAND_PANEL_HEIGHT - 1U
};
STATIC EFI_ABSOLUTE_POINTER_PROTOCOL mPointer = {
  .Reset    = TouchReset,
  .GetState = TouchGetState,
  .Mode     = &mMode
};

STATIC BOOLEAN LoadFirmwareFromVolumes (VOID) {
  EFI_HANDLE *Handles = NULL;
  UINTN       Count = 0;
  if (EFI_ERROR (gBS->LocateHandleBuffer (ByProtocol, &gEfiSimpleFileSystemProtocolGuid, NULL, &Count, &Handles))) {
    return FALSE;
  }
  BOOLEAN Found = FALSE;
  for (UINTN i = 0; (i < Count) && !Found; ++i) {
    VOID  *Buf = NULL;
    UINTN  Sz  = 0;
    if (!EFI_ERROR (UniXNUReadFile (Handles[i], ICELAND_TOUCH_FW_PATH, &Buf, &Sz))) {
      if ((Sz > 0) && (nvt_fw_parse_nt36536 (&mFw, (CONST uint8_t *)Buf, (size_t)Sz) == 0)) {
        mFwBuf  = Buf;
        mFwSize = Sz;
        Found   = TRUE;
      } else {
        FreePool (Buf);
      }
    }
  }
  FreePool (Handles);
  return Found;
}

STATIC CONST CHAR8 *StartController (VOID) {
  if (!LoadFirmwareFromVolumes ()) {
    return "no-firmware";
  }
  ZeroMem (&mBus, sizeof (mBus));
  ZeroMem (&mChip, sizeof (mChip));
  mBus.xfer     = BitBangXfer;
  mBus.delay_ms = BitBangDelayMs;
  mChip.bus     = &mBus;
  mChip.scratch = mScratch;
  mChip.rxbuf   = mRxBuf;

  mSpi.half_cycle_ticks = touch_spi_half_cycle_ticks (ReadCntFrq (), ICELAND_TOUCH_SPI_MAX_HZ);
  ClaimPins ();
  touch_sleep_ms (50U);

  if (nvt_identify_nt36536 (&mChip) != 0) {
    return "identify";
  }
  if (nvt_download_firmware_nt36536 (&mChip, &mFw) != 0) {
    return "fw-download";
  }
  struct nvt_fw_info Info;
  if (nvt_get_fw_info_nt36536 (&mChip, &Info) != 0) {
    return "fw-info";
  }
  if (EFI_ERROR (gBS->CreateEvent (EVT_NOTIFY_WAIT, TPL_CALLBACK, TouchWaitNotify, NULL, &mPointer.WaitForInput))) {
    return "event";
  }
  return NULL;
}

EFI_ABSOLUTE_POINTER_PROTOCOL *ErhaiEnsureTouchReady (UINTN *LoadMs) {
  if (LoadMs != NULL) {
    *LoadMs = 0;
  }
  if (!mTried) {
    UINT64       Freq   = ReadCntFrq ();
    UINT64       Start  = ReadCntPct ();
    CONST CHAR8 *Failed = StartController ();
    mTried = TRUE;
    mReady = (Failed == NULL);
    UINTN Ms = (UINTN)(((ReadCntPct () - Start) * 1000ULL) / Freq);
    if (LoadMs != NULL) {
      *LoadMs = Ms;
    }
    CHAR8 Line[80];
    AsciiSPrint (Line, sizeof (Line), "touch: %a%a (%u ms)\n",
                 mReady ? "ready" : "disabled: ",
                 mReady ? "" : Failed,
                 (UINT32)Ms);
    MenuCheckpoint (Line);
    if (!mReady) {
      ErhaiTouchRelease ();
      if (mFwBuf != NULL) {
        FreePool (mFwBuf);
        mFwBuf  = NULL;
        mFwSize = 0;
      }
    }
  } else if (mReady && !mClaimed) {
    ClaimPins ();
  }
  return mReady ? &mPointer : NULL;
}
