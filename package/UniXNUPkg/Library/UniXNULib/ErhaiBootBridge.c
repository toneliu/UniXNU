// SPDX-License-Identifier: BSD-2-Clause-Patent
// Safe Phase 1A UniXNU boot manager bridge for OnePlus Pad 3 Pro (OPD2513 / SM8850P).
//
// Design invariants for Phase 1A:
//   - No unverified PMIC SPMI/SDAM writes (PMK8850 SDAM2 & reboot-reason offsets are not
//     yet captured from live OPD2513 DTB; Android/Fastboot actions stay safely read-only
//     and return EFI_UNSUPPORTED so the user stays in the menu).
//   - Cancels Opd2513UfsLogDxe's 25s BDS fallback timer and pings Gunyah WDT (when
//     supported) via gIcelandMenuWdtProtocolGuid so idling in the menu never resets or
//     triggers 900E.
//   - Keeps all non-destructive utility actions (Restart / Power off via PSCI) working.
#include "Internal.h"
#include "BootHandoff.h"

typedef EFI_STATUS (EFIAPI *ICELAND_MENU_WDT_FN)(VOID);

typedef struct {
  UINT32               Revision;
  ICELAND_MENU_WDT_FN  CancelBdsTimer;
  ICELAND_MENU_WDT_FN  KickGunyahWdt;
} ICELAND_MENU_WDT_PROTOCOL;

STATIC ICELAND_MENU_WDT_PROTOCOL  *mWdtProto;
STATIC BOOLEAN                     mWdtLookedUp;
STATIC BOOLEAN                     mBdsTimerCancelled;

STATIC
ICELAND_MENU_WDT_PROTOCOL *
GetWdtProtocol (
  VOID
  )
{
  if (!mWdtLookedUp) {
    mWdtLookedUp = TRUE;
    if (EFI_ERROR (gBS->LocateProtocol (&gIcelandMenuWdtProtocolGuid, NULL, (VOID **)&mWdtProto))) {
      mWdtProto = NULL;
    }
  }
  return mWdtProto;
}

VOID
MenuCheckpoint (
  IN CONST CHAR8  *Message
  )
{
  if (Message != NULL) {
    UniXNULog ("iceland: %a", Message);
  }
}

VOID
ErhaiMenuWatchdogKick (
  VOID
  )
{
  ICELAND_MENU_WDT_PROTOCOL  *Wdt = GetWdtProtocol ();

  if (Wdt == NULL) {
    return;
  }
  if (!mBdsTimerCancelled && (Wdt->CancelBdsTimer != NULL)) {
    mBdsTimerCancelled = TRUE;
    (VOID)Wdt->CancelBdsTimer ();
  }
  if (Wdt->KickGunyahWdt != NULL) {
    (VOID)Wdt->KickGunyahWdt ();
  }
}

EFI_STATUS
ErhaiBootActionAndroid (
  VOID
  )
{
  UniXNULog ("iceland: Android action disabled in Phase 1A (awaiting verified PMK8850 SDAM2 offset)");
  return EFI_UNSUPPORTED;
}

EFI_STATUS
ErhaiBootActionFastboot (
  VOID
  )
{
  UniXNULog ("iceland: Fastboot action disabled in Phase 1A (awaiting verified PMK8850 reboot-reason offset)");
  return EFI_UNSUPPORTED;
}

VOID
ErhaiApplyStage0Handoff (
  IN OUT UNIXNU_CONFIG  *Config
  )
{
  (VOID)Config;
  /* Phase 1A: no Stage 0 mailbox or SDAM2 access yet. */
}

UINT32
ErhaiGetInstalledOs (
  VOID
  )
{
  /* Expose all configured entries in unixnu.toml during Phase 1A menu validation. */
  return STAGE0_OS_ALL_MASK;
}

BOOLEAN
ErhaiHasEmbeddedDarwinBundle (
  VOID
  )
{
  return FALSE;
}

VOID
ErhaiMenuNoteHealthyExit (
  VOID
  )
{
  ErhaiMenuWatchdogKick ();
}

VOID
ErhaiBeforeStartEntry (
  IN CONST CHAR8  *EntryId OPTIONAL
  )
{
  (VOID)EntryId;
  ErhaiMenuWatchdogKick ();
}

VOID
ErhaiAfterEntryReturned (
  IN CONST CHAR8  *EntryId OPTIONAL
  )
{
  (VOID)EntryId;
  ErhaiMenuWatchdogKick ();
}

VOID
ErhaiHandleEntryFailed (
  IN CONST UNIXNU_CONFIG  *Config,
  IN UINTN                FailedIndex,
  IN CONST UNIXNU_ENTRY   *Entry
  )
{
  (VOID)Config;
  (VOID)FailedIndex;
  if ((Entry != NULL) && (Entry->Id != NULL)) {
    UniXNULog ("iceland: entry '%a' failed; returning to menu", Entry->Id);
  }
}

BOOLEAN
ErhaiSelectAutoTarget (
  IN  CONST UNIXNU_CONFIG  *Config,
  OUT UINTN                *OutIndex
  )
{
  if ((Config == NULL) || (OutIndex == NULL) || (Config->EntryCount == 0)) {
    return FALSE;
  }
  *OutIndex = (Config->DefaultIndex < Config->EntryCount) ? Config->DefaultIndex : 0;
  return TRUE;
}

UINTN
ErhaiGetResumeCountdownSec (
  IN CONST UNIXNU_CONFIG  *Config
  )
{
  if ((Config != NULL) && (Config->FallbackTimeout > 0)) {
    return (UINTN)Config->FallbackTimeout;
  }
  return 15U;
}

VOID
ErhaiEnterTerminal (
  VOID
  )
{
  UniXNULog ("iceland: no bootable target; resetting in 5 s");
  ErhaiMenuWatchdogKick ();
  gBS->Stall (5000000);
  gRT->ResetSystem (EfiResetCold, EFI_SUCCESS, 0, NULL);
}

EFI_HANDLE
ErhaiFindPartitionByName (
  IN CONST CHAR8  *Name
  )
{
  (VOID)Name;
  /* Phase 1B will wire IcelandUfsEspDxe GPT partition lookups. */
  return NULL;
}

EFI_STATUS
ErhaiTransplantLinuxFdt (
  IN OUT VOID  *Tree
  )
{
  (VOID)Tree;
  return EFI_SUCCESS;
}

EFI_STATUS
ErhaiLoadEntryArgs (
  IN  EFI_HANDLE    Volume,
  IN  CONST CHAR16  *ArgsFile,
  IN  CONST CHAR16  *ExtraArgs OPTIONAL,
  OUT CHAR16        **OutOptions
  )
{
  (VOID)Volume;
  (VOID)ArgsFile;
  (VOID)ExtraArgs;
  if (OutOptions != NULL) {
    *OutOptions = NULL;
  }
  return EFI_UNSUPPORTED;
}
