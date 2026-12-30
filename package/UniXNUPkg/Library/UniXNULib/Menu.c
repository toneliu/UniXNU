/** @file
  Menu loop: input, countdown and idle rotation.

  Degradation rules (see README):
  - No input device: the timeout always runs (fallback_timeout replaces a
    negative timeout) and the highlight rotates through the entries.
  - Any key press stops both the countdown and the rotation.
  - The countdown always boots the default entry; rotation is display only.

  Copyright (c) 2026, UniXNU contributors. All rights reserved.
  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#include "Internal.h"
#include "PickerLogic.h"

#define TICK_MS             100
#define DEFAULT_ROTATE_SEC  2

#ifndef SCAN_SUSPEND
#define SCAN_SUSPEND  0x0102
#endif

//
// Every menu, submenu and dialog waits for input here and nowhere else, so none
// can sit idle without feeding the Gunyah watchdog (30 s bark, 32 s bite; Linux
// drivers/watchdog/gunyah_wdt.c). Events[0] is the caller's periodic TICK_MS
// timer, which bounds each wait.
//
STATIC
EFI_STATUS
MenuWait (
  IN  UINTN      EventCount,
  IN  EFI_EVENT  *Events,
  OUT UINTN      *Signaled
  )
{
  ErhaiMenuWatchdogKick ();
  return gBS->WaitForEvent (EventCount, Events, Signaled);
}

//
// Physical input = a SimpleTextIn instance that sits on a device path; the
// ConSplitter's virtual handle has none.
//
STATIC
UINTN
CountInputDevices (
  VOID
  )
{
  EFI_STATUS  Status;
  EFI_HANDLE  *Handles;
  UINTN       Count;
  UINTN       Index;
  UINTN       Physical;
  VOID        *Path;

  if (gST->ConIn == NULL) {
    return 0;
  }

  Status = gBS->LocateHandleBuffer (ByProtocol, &gEfiSimpleTextInProtocolGuid, NULL, &Count, &Handles);
  if (EFI_ERROR (Status)) {
    return 0;
  }

  Physical = 0;
  for (Index = 0; Index < Count; Index++) {
    if (!EFI_ERROR (gBS->HandleProtocol (Handles[Index], &gEfiDevicePathProtocolGuid, &Path))) {
      Physical++;
    }
  }

  FreePool (Handles);
  return Physical;
}

STATIC
VOID
DrawCountdown (
  IN UNIXNU_UI      *Ui,
  IN UNIXNU_CONFIG  *Config,
  IN UINTN          TargetIndex,
  IN BOOLEAN        Terminal,
  IN BOOLEAN        HasInput,
  IN INTN           RemainingMs
  )
{
  CHAR16  Line[128];

  if (UniXNUUiPickerIsActive (Ui)) {
    UniXNUUiPickerDrawCountdown (Ui, Config, TargetIndex, Terminal, HasInput, RemainingMs);
    return;
  }

  if (RemainingMs >= 0) {
    if (Terminal) {
      UnicodeSPrint (
        Line,
        sizeof (Line),
        L"Entering recovery in %u s",
        (UINT32)((RemainingMs + 999) / 1000)
        );
    } else {
      UnicodeSPrint (
        Line,
        sizeof (Line),
        L"Booting %s in %u s",
        Config->Entries[TargetIndex].Title,
        (UINT32)((RemainingMs + 999) / 1000)
        );
    }
  } else {
    UnicodeSPrint (Line, sizeof (Line), L"Select an entry");
  }

  UniXNUUiDrawStatus (Ui, 0, Line);
}

STATIC
UINTN
MenuRunInternal (
  IN UNIXNU_UI         *Ui,
  IN UNIXNU_CONFIG     *Config,
  IN UNIXNU_MENU_MODE  Mode,
  IN BOOLEAN           IsTools
  )
{
  EFI_STATUS                     Status;
  EFI_EVENT                      Timer;
  EFI_EVENT                      Events[3];
  UINTN                          EventCount;
  UINTN                          KeyEvent;
  UINTN                          TouchEvent;
  UINTN                          Signaled;
  EFI_INPUT_KEY                  Key;
  EFI_ABSOLUTE_POINTER_PROTOCOL  *Touch;
  BOOLEAN                        TouchDown;
  BOOLEAN                        Picker;
  UINTN                          FocusCount;
  UINTN                          Selected;
  UINTN          Previous;
  UINTN          Index;
  BOOLEAN        HasInput;
  BOOLEAN        UserActive;
  BOOLEAN        CountdownTerminal;
  UINTN          CountdownTarget;
  UINTN          AutoIndex;
  INTN           RemainingMs;
  UINTN          IdleMs;
  UINTN          IdleLimitMs;
  UINTN          RotateMs;
  UINTN          RotateAccum;
  INTN           LastShownSecond;
  UINTN          Count;
  UINTN          LoadMs;

  Count             = Config->EntryCount;
  Picker            = !IsTools && UniXNUUiPickerIsActive (Ui);
  FocusCount        = Picker ? (Count + 1) : Count;
  Selected          = Config->DefaultIndex;
  Touch             = NULL;
  TouchEvent        = 0;
  KeyEvent          = 0;
  TouchDown         = FALSE;
  HasInput          = (CountInputDevices () > 0);
  CountdownTarget   = Config->DefaultIndex;
  CountdownTerminal = FALSE;
  IdleLimitMs       = ((Config->FallbackTimeout > 0) ? Config->FallbackTimeout : 1) * 1000;
  IdleMs            = 0;

  if (IsTools) {
    RemainingMs = -1;
  } else if (Mode == UniXNUMenuAfterFailure) {
    if (ErhaiSelectAutoTarget (Config, &AutoIndex)) {
      CountdownTarget   = AutoIndex;
      CountdownTerminal = FALSE;
    } else {
      CountdownTerminal = TRUE;
    }
    RemainingMs = (INTN)IdleLimitMs;
  } else if ((Mode == UniXNUMenuWait) || (Config->Timeout < 0)) {
    if (HasInput) {
      RemainingMs = -1;
    } else {
      if (ErhaiSelectAutoTarget (Config, &AutoIndex)) {
        CountdownTarget   = AutoIndex;
        CountdownTerminal = FALSE;
      } else {
        CountdownTerminal = TRUE;
      }
      RemainingMs = (INTN)IdleLimitMs;
    }
  } else if (Config->Timeout == 0) {
    if (!ErhaiSelectAutoTarget (Config, &AutoIndex)) {
      UniXNULog ("menu: timeout 0, no bootable system, entering terminal state");
      ErhaiEnterTerminal ();
      return Config->DefaultIndex;
    }
    UniXNULog (
      "menu: timeout 0, booting %u '%a'",
      (UINT32)AutoIndex,
      (Config->Entries[AutoIndex].Id != NULL) ? Config->Entries[AutoIndex].Id : "?"
      );
    return AutoIndex;
  } else {
    if (ErhaiSelectAutoTarget (Config, &AutoIndex)) {
      CountdownTarget   = AutoIndex;
      CountdownTerminal = FALSE;
      RemainingMs       = Config->Timeout * 1000;
    } else {
      CountdownTerminal = TRUE;
      RemainingMs       = (INTN)IdleLimitMs;
    }
  }

  RotateMs = Config->RotateSeconds * 1000;
  if (!HasInput && (RotateMs == 0)) {
    RotateMs = DEFAULT_ROTATE_SEC * 1000;
  }

  if (Picker && (RemainingMs > 0) && !CountdownTerminal) {
    Selected = CountdownTarget;
  }

  UniXNUUiDrawFrame (Ui, Config);
  for (Index = 0; Index < FocusCount; Index++) {
    UniXNUUiDrawEntry (Ui, Config, Index, Index == Selected);
  }

  if (!Picker) {
    UniXNUUiDrawStatus (
      Ui,
      1,
      HasInput ? L"Up/Down: select    Enter: boot    1-9: boot entry    Esc: stop timer"
               : L"No input device: the default entry boots when the timer ends"
      );
  }
  if (Ui->Notice[0] != L'\0') {
    UniXNUUiDrawStatus (Ui, 2, Ui->Notice);
  }

  UniXNULog (
    "menu: shown %u entries, default %u '%a', timeout %d ms, input %a, rotate %u ms",
    (UINT32)Count,
    (UINT32)Config->DefaultIndex,
    (Config->Entries[Config->DefaultIndex].Id != NULL) ? Config->Entries[Config->DefaultIndex].Id : "?",
    (INT32)RemainingMs,
    HasInput ? "yes" : "no",
    (UINT32)RotateMs
    );

  if (Picker) {
    //
    // Touch starts behind the drawn menu, on the countdown's time. The timer starts only afterwards, so no tick that
    // came due meanwhile goes ahead of a key pressed meanwhile.
    //
    DrawCountdown (Ui, Config, CountdownTarget, CountdownTerminal, HasInput, RemainingMs);
    Touch = ErhaiEnsureTouchReady (&LoadMs);
    if (Touch != NULL) {
      HasInput = TRUE;
      Touch->Reset (Touch, FALSE);
    }
    if (RemainingMs > 0) {
      RemainingMs = MAX (RemainingMs - (INTN)LoadMs, 1);
    }
  }

  Status = gBS->CreateEvent (EVT_TIMER, TPL_CALLBACK, NULL, NULL, &Timer);
  if (EFI_ERROR (Status)) {
    if (IsTools) {
      return 0;
    }
    if (ErhaiSelectAutoTarget (Config, &AutoIndex)) {
      return AutoIndex;
    }
    ErhaiEnterTerminal ();
    return Config->DefaultIndex;
  }

  gBS->SetTimer (Timer, TimerPeriodic, EFI_TIMER_PERIOD_MILLISECONDS (TICK_MS));

  EventCount           = 0;
  Events[EventCount++] = Timer;
  if (gST->ConIn != NULL) {
    KeyEvent             = EventCount;
    Events[EventCount++] = gST->ConIn->WaitForKey;
  }
  if (Touch != NULL) {
    TouchEvent           = EventCount;
    Events[EventCount++] = Touch->WaitForInput;
  }

  UserActive      = FALSE;
  RotateAccum     = 0;
  LastShownSecond = -2;
  for ( ; ;) {
    INTN  Second = (RemainingMs < 0) ? -1 : (RemainingMs + 999) / 1000;

    if (Second != LastShownSecond) {
      DrawCountdown (Ui, Config, CountdownTarget, CountdownTerminal, HasInput, RemainingMs);
      LastShownSecond = Second;
    }

    Status = MenuWait (EventCount, Events, &Signaled);
    if (EFI_ERROR (Status)) {
      break;
    }

    Previous = Selected;
    if (Signaled == 0) {
      if (RemainingMs > 0) {
        RemainingMs -= TICK_MS;
        if (RemainingMs <= 0) {
          if (CountdownTerminal) {
            UniXNULog ("menu: timeout, no bootable system, entering terminal state");
            gBS->SetTimer (Timer, TimerCancel, 0);
            gBS->CloseEvent (Timer);
            ErhaiEnterTerminal ();
            return Config->DefaultIndex;
          }
          UniXNULog ("menu: timeout, booting %u", (UINT32)CountdownTarget);
          Selected = CountdownTarget;
          break;
        }
      } else {
        IdleMs += TICK_MS;
        if (IdleMs >= IdleLimitMs) {
          IdleMs = 0;
          if (IsTools) {
            UniXNULog ("tools: idle timeout, returning to menu");
            Selected = 0;
            break;
          }
          if (!ErhaiSelectAutoTarget (Config, &AutoIndex)) {
            UniXNULog ("menu: idle timeout, no bootable system, entering terminal state");
            gBS->SetTimer (Timer, TimerCancel, 0);
            gBS->CloseEvent (Timer);
            ErhaiEnterTerminal ();
            return Config->DefaultIndex;
          }
          UINTN  ResumeSec = ErhaiGetResumeCountdownSec (Config);
          if (ResumeSec == 0) {
            UniXNULog ("menu: idle timeout, booting %u", (UINT32)AutoIndex);
            Selected = AutoIndex;
            break;
          }
          UserActive        = FALSE;
          CountdownTarget   = AutoIndex;
          CountdownTerminal = FALSE;
          Selected          = CountdownTarget;
          RemainingMs       = (INTN)ResumeSec * 1000;
          LastShownSecond   = -2;
          UniXNULog ("menu: idle timeout, resuming %u s countdown to %u", (UINT32)ResumeSec, (UINT32)CountdownTarget);
        }
      }

      if (!UserActive && (RotateMs > 0) && (Count > 1)) {
        RotateAccum += TICK_MS;
        if (RotateAccum >= RotateMs) {
          RotateAccum = 0;
          Selected    = (Selected + 1) % Count;
        }
      }
    } else if ((TouchEvent != 0) && (Signaled == TouchEvent)) {
      EFI_ABSOLUTE_POINTER_STATE  Pt;
      if (EFI_ERROR (Touch->GetState (Touch, &Pt))) {
        continue;
      }
      BOOLEAN  Pressed = (Pt.ActiveButtons & EFI_ABSP_TouchActive) != 0;
      if (!Pressed || TouchDown) {
        TouchDown = Pressed;
        continue;
      }
      TouchDown = TRUE;
      UINT32  Sx  = picker_scale_coord (Pt.CurrentX, Touch->Mode->AbsoluteMinX, Touch->Mode->AbsoluteMaxX, Ui->Width);
      UINT32  Sy  = picker_scale_coord (Pt.CurrentY, Touch->Mode->AbsoluteMinY, Touch->Mode->AbsoluteMaxY, Ui->Height);
      INTN    Hit = UniXNUUiPickerHitTest (Sx, Sy);
      enum picker_tap_act  Act = picker_resolve_tap ((pkr_u32)Selected, (int)Hit, (pkr_u32)Count);
      if (Act == PICKER_TAP_NONE) {
        continue;
      }
      IdleMs            = 0;
      UserActive        = TRUE;
      RemainingMs       = -1;
      CountdownTerminal = FALSE;
      if (Act == PICKER_TAP_LANG) {
        UniXNUUiPickerToggleLang (Ui, Config, Selected);
        LastShownSecond = -2;
        continue;
      }
      if (Act == PICKER_TAP_ACTIVATE) {
        UniXNULog ("menu: touch, booting %u", (UINT32)Selected);
        break;
      }
      Selected = (UINTN)Hit;
    } else if ((KeyEvent != 0) && (Signaled == KeyEvent)) {
      if (EFI_ERROR (gST->ConIn->ReadKeyStroke (gST->ConIn, &Key))) {
        continue;
      }

      IdleMs = 0;
      if (!UserActive) {
        //
        // The first key pauses the countdown; for picker keep the highlighted
        // countdown target so key and touch confirm the same entry.
        //
        UserActive        = TRUE;
        RemainingMs       = -1;
        Selected          = (Picker && !CountdownTerminal && (RotateMs == 0)) ? CountdownTarget : Config->DefaultIndex;
        CountdownTerminal = FALSE;
      } else if (RemainingMs >= 0) {
        RemainingMs       = -1;
        CountdownTerminal = FALSE;
      }

      if ((Key.ScanCode == SCAN_UP) || (Key.UnicodeChar == L'k')) {
        Selected = (Selected + FocusCount - 1) % FocusCount;
      } else if ((Key.ScanCode == SCAN_DOWN) || (Key.UnicodeChar == L'j')) {
        Selected = (Selected + 1) % FocusCount;
      } else if (Key.ScanCode == SCAN_HOME) {
        Selected = 0;
      } else if (Key.ScanCode == SCAN_END) {
        Selected = FocusCount - 1;
      } else if ((Key.UnicodeChar >= L'1') && (Key.UnicodeChar <= L'9') && ((UINTN)(Key.UnicodeChar - L'1') < Count)) {
        Selected = Key.UnicodeChar - L'1';
        UniXNULog ("menu: key %c, booting %u", Key.UnicodeChar, (UINT32)Selected);
        break;
      } else if ((Key.UnicodeChar == CHAR_CARRIAGE_RETURN) || (Key.UnicodeChar == CHAR_LINEFEED) ||
                 (Key.UnicodeChar == L' ') || (Key.ScanCode == SCAN_RIGHT) || (Key.ScanCode == SCAN_SUSPEND))
      {
        if (Picker && (Selected == Count)) {
          UniXNUUiPickerToggleLang (Ui, Config, Selected);
          LastShownSecond = -2;
          continue;
        }
        UniXNULog ("menu: enter, booting %u", (UINT32)Selected);
        break;
      }
    }

    if (Selected != Previous) {
      UniXNUUiDrawEntry (Ui, Config, Previous, FALSE);
      UniXNUUiDrawEntry (Ui, Config, Selected, TRUE);
    }
  }

  gBS->SetTimer (Timer, TimerCancel, 0);
  gBS->CloseEvent (Timer);
  if (Selected >= Count) {
    Selected = Config->DefaultIndex;
  }
  return Selected;
}

UINTN
UniXNUMenuRun (
  IN UNIXNU_UI         *Ui,
  IN UNIXNU_CONFIG     *Config,
  IN UNIXNU_MENU_MODE  Mode
  )
{
  return MenuRunInternal (Ui, Config, Mode, FALSE);
}

//
// The Tools submenu reuses the ordinary menu loop against a temporary config
// whose entries are the installed menu plugins plus a leading Back entry. The
// selected plugin draws between the header and footer; DrawStatus lets it
// update the footer without owning it.
//
STATIC UNIXNU_UI  *mToolsUi;

STATIC
VOID
EFIAPI
ToolsDrawStatus (
  IN CONST UNIXNU_MENU_PLUGIN_PROTOCOL  *This,
  IN UINTN                              Line,
  IN CONST CHAR16                       *Text
  )
{
  (VOID)This;
  if (mToolsUi != NULL) {
    UniXNUUiDrawStatus (mToolsUi, Line, Text);
  }
}

VOID
UniXNUMenuRunTools (
  IN UNIXNU_UI      *Ui,
  IN UNIXNU_CONFIG  *Config
  )
{
  EFI_STATUS                   Status;
  EFI_HANDLE                   *Handles;
  UINTN                        HandleCount;
  UINTN                        Index;
  UINTN                        PluginCount;
  UNIXNU_MENU_PLUGIN_PROTOCOL  **Plugins;
  UNIXNU_ENTRY                 *Entries;
  UNIXNU_CONFIG                Tools;
  UNIXNU_PLUGIN_RECT           Content;
  UINTN                        Selected;
  CHAR16                       SavedNotice[sizeof (Ui->Notice) / sizeof (Ui->Notice[0])];

  if (Ui->Mode != UniXNUUiGraphics) {
    return;
  }

  Handles     = NULL;
  Plugins     = NULL;
  Entries     = NULL;
  PluginCount = 0;

  Status = gBS->LocateHandleBuffer (
                  ByProtocol,
                  &gUniXNUMenuPluginProtocolGuid,
                  NULL,
                  &HandleCount,
                  &Handles
                  );
  if (EFI_ERROR (Status) || (HandleCount == 0)) {
    UniXNULog ("tools: no menu plugins installed");
    goto Done;
  }

  Plugins = AllocateZeroPool (HandleCount * sizeof (*Plugins));
  if (Plugins == NULL) {
    goto Done;
  }

  for (Index = 0; Index < HandleCount; Index++) {
    UNIXNU_MENU_PLUGIN_PROTOCOL  *Plugin;

    if (EFI_ERROR (gBS->HandleProtocol (Handles[Index], &gUniXNUMenuPluginProtocolGuid, (VOID **)&Plugin)) ||
        (Plugin == NULL) ||
        (Plugin->Signature != UNIXNU_MENU_PLUGIN_PROTOCOL_SIGNATURE) ||
        (Plugin->Version != UNIXNU_MENU_PLUGIN_PROTOCOL_VERSION) ||
        (Plugin->Run == NULL))
    {
      continue;
    }

    Plugins[PluginCount++] = Plugin;
  }

  if (PluginCount == 0) {
    UniXNULog ("tools: %u handle(s), none usable", (UINT32)HandleCount);
    goto Done;
  }

  Entries = AllocateZeroPool ((PluginCount + 1) * sizeof (*Entries));
  if (Entries == NULL) {
    goto Done;
  }

  //
  // Back is first so a first key press cannot launch a tool; the default
  // highlight starts on Back and any Up/Down/Enter press takes over cleanly.
  //
  Entries[0].Id     = "back";
  Entries[0].Title  = L"Back";
  Entries[0].Type   = UniXNUEntryAction;
  Entries[0].Action = UniXNUActionNone;
  for (Index = 0; Index < PluginCount; Index++) {
    Entries[Index + 1].Id     = "tool";
    Entries[Index + 1].Title  = (CHAR16 *)Plugins[Index]->Title;
    Entries[Index + 1].Type   = UniXNUEntryAction;
    Entries[Index + 1].Action = UniXNUActionNone;
  }

  Tools              = *Config;
  Tools.Entries      = Entries;
  Tools.EntryCount   = PluginCount + 1;
  Tools.DefaultIndex = 0;
  Tools.Timeout      = -1;
  Tools.Error[0]     = '\0';
  Tools.Notice[0]    = '\0';

  CopyMem (SavedNotice, Ui->Notice, sizeof (SavedNotice));
  Ui->Notice[0] = L'\0';
  for ( ; ;) {
    Selected = MenuRunInternal (Ui, &Tools, UniXNUMenuWait, TRUE);
    if ((Selected == 0) || (Selected > PluginCount)) {
      break;
    }

    Content.X      = 0;
    Content.Y      = (UINT32)Ui->ContentTop;
    Content.Width  = Ui->Width;
    Content.Height = (UINT32)((Ui->ContentBottom > Ui->ContentTop) ? Ui->ContentBottom - Ui->ContentTop : 0);

    mToolsUi = Ui;
    Plugins[Selected - 1]->Run (
                            Plugins[Selected - 1],
                            Ui->Gop,
                            &Content,
                            ToolsDrawStatus
                            );
    mToolsUi = NULL;
  }

  CopyMem (Ui->Notice, SavedNotice, sizeof (SavedNotice));

Done:
  if (Entries != NULL) {
    FreePool (Entries);
  }

  if (Plugins != NULL) {
    FreePool (Plugins);
  }

  if (Handles != NULL) {
    FreePool (Handles);
  }
}

BOOLEAN
UniXNUMenuConfirm (
  IN  UNIXNU_UI     *Ui,
  IN  UNIXNU_ENTRY  *Entry,
  IN  UINTN         FallbackTimeoutSec,
  OUT UINTN         *Choice
  )
{
  EFI_STATUS                     Status;
  EFI_EVENT                      Timer;
  EFI_EVENT                      Events[3];
  UINTN                          EventCount;
  UINTN                          KeyEvent;
  UINTN                          TouchEvent;
  EFI_INPUT_KEY                  Key;
  EFI_ABSOLUTE_POINTER_PROTOCOL  *Touch;
  BOOLEAN                        TouchDown;
  UINTN                          Signaled;
  UINTN                          Shown;
  UINTN                          Items;
  UINTN                          LoadMs;
  UINTN                          IdleMs;
  UINTN                          IdleLimitMs;
  BOOLEAN                        Confirmed;
  BOOLEAN                        NeedsRedraw;
  CHAR16                         Line[160];

  *Choice   = 0;
  Touch     = NULL;
  TouchDown = FALSE;
  if (UniXNUUiPickerIsActive (Ui)) {
    Touch = ErhaiEnsureTouchReady (&LoadMs);
  }
  if ((Touch == NULL) && (CountInputDevices () == 0)) {
    UniXNULog ("menu: confirmation needs an input device, cancelled");
    return FALSE;
  }

  //
  // With choices the items are the choices and then Cancel, and Cancel is shown first, so the first press cannot confirm anything.
  //
  Items = (Entry->ConfirmCount > 0) ? Entry->ConfirmCount + 1 : 0;
  Shown = Items > 0 ? Items - 1 : 0;

  UnicodeSPrint (Line, sizeof (Line), L"%s", Entry->Confirm);
  UniXNUUiDrawStatus (Ui, 0, Line);
  if (Touch != NULL) {
    UniXNUUiDrawStatus (Ui, 2, Items > 0 ? L"Vol / L-R Tap: choose     Power / Mid Tap: confirm"
                                         : L"Power / Mid Tap = confirm     other = cancel");
  } else {
    UniXNUUiDrawStatus (Ui, 2, Items > 0 ? L"Volume keys: choose     Power key: confirm"
                                         : L"Power key = confirm     any other key = cancel");
  }

  //
  // The press that chose the entry, and anything typed since, must not answer the question.
  //
  gBS->Stall (500000);
  if (gST->ConIn != NULL) {
    while (!EFI_ERROR (gST->ConIn->ReadKeyStroke (gST->ConIn, &Key))) {
    }
  }
  if (Touch != NULL) {
    Touch->Reset (Touch, FALSE);
  }

  Timer  = NULL;
  Status = gBS->CreateEvent (EVT_TIMER, TPL_CALLBACK, NULL, NULL, &Timer);
  if (EFI_ERROR (Status)) {
    return FALSE;
  }
  Status = gBS->SetTimer (Timer, TimerPeriodic, EFI_TIMER_PERIOD_MILLISECONDS (TICK_MS));
  if (EFI_ERROR (Status)) {
    gBS->CloseEvent (Timer);
    return FALSE;
  }

  EventCount = 0;
  KeyEvent   = 0;
  TouchEvent = 0;
  Events[EventCount++] = Timer;
  if (gST->ConIn != NULL) {
    KeyEvent             = EventCount;
    Events[EventCount++] = gST->ConIn->WaitForKey;
  }
  if (Touch != NULL) {
    TouchEvent           = EventCount;
    Events[EventCount++] = Touch->WaitForInput;
  }
  IdleLimitMs = ((FallbackTimeoutSec > 0) ? FallbackTimeoutSec : 1) * 1000;
  IdleMs      = 0;
  Confirmed   = FALSE;
  NeedsRedraw = TRUE;

  for ( ; ;) {
    if (NeedsRedraw) {
      if (Items > 0) {
        CONST CHAR16  *CancelStr = UniXNUUiPickerIsActive (Ui) ? UniXNUUiPickerCancelStr () : L"Cancel";
        UnicodeSPrint (Line, sizeof (Line), L"<  %s  >", (Shown + 1 == Items) ? CancelStr : Entry->ConfirmTitles[Shown]);
        UniXNUUiDrawStatus (Ui, 1, Line);
      } else {
        UniXNUUiDrawStatus (Ui, 1, L"");
      }
      NeedsRedraw = FALSE;
    }

    if (EFI_ERROR (MenuWait (EventCount, Events, &Signaled))) {
      break;
    }

    if (Signaled == 0) {
      IdleMs += TICK_MS;
      if (IdleMs >= IdleLimitMs) {
        UniXNULog ("menu: confirmation timed out, cancelled");
        break;
      }
      continue;
    }

    if ((TouchEvent != 0) && (Signaled == TouchEvent)) {
      EFI_ABSOLUTE_POINTER_STATE  Pt;
      if (EFI_ERROR (Touch->GetState (Touch, &Pt))) {
        continue;
      }
      BOOLEAN  Pressed = (Pt.ActiveButtons & EFI_ABSP_TouchActive) != 0;
      if (!Pressed || TouchDown) {
        TouchDown = Pressed;
        continue;
      }
      TouchDown = TRUE;
      UINT32               Sx = picker_scale_coord (Pt.CurrentX, Touch->Mode->AbsoluteMinX, Touch->Mode->AbsoluteMaxX, Ui->Width);
      enum picker_cfm_act  Za = picker_confirm_zone (Sx, Ui->Width, Items > 0);
      ZeroMem (&Key, sizeof (Key));
      if (Za == PICKER_CFM_PREV) {
        Key.ScanCode = SCAN_UP;
      } else if (Za == PICKER_CFM_NEXT) {
        Key.ScanCode = SCAN_DOWN;
      } else if (Za == PICKER_CFM_OK) {
        Key.UnicodeChar = CHAR_CARRIAGE_RETURN;
      } else {
        Key.ScanCode = SCAN_ESC;
      }
    } else if ((KeyEvent == 0) || EFI_ERROR (gST->ConIn->ReadKeyStroke (gST->ConIn, &Key))) {
      continue;
    }

    IdleMs = 0;

    if (Items > 0) {
      if (Key.ScanCode == SCAN_UP) {
        Shown       = (Shown + Items - 1) % Items;
        NeedsRedraw = TRUE;
        continue;
      }

      if (Key.ScanCode == SCAN_DOWN) {
        Shown       = (Shown + 1) % Items;
        NeedsRedraw = TRUE;
        continue;
      }
    }

    if ((Key.UnicodeChar == CHAR_CARRIAGE_RETURN) || (Key.UnicodeChar == CHAR_LINEFEED)) {
      if (Items > 0) {
        if (Shown + 1 == Items) {
          break;
        }

        *Choice = Shown;
      }

      UniXNULog ("menu: confirmed '%a' choice %u", (Entry->Id != NULL) ? Entry->Id : "?", (UINT32)*Choice);
      Confirmed = TRUE;
      break;
    }

    break;
  }

  gBS->SetTimer (Timer, TimerCancel, 0);
  gBS->CloseEvent (Timer);
  return Confirmed;
}
