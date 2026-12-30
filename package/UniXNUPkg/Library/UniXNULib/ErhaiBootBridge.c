// SPDX-License-Identifier: BSD-2-Clause-Patent
// OnePlus Pad 3 Pro (OPD2513 / SM8850P) Phase 1B UniXNU boot manager bridge.
//
// Added in Phase 1B:
//   - Real GPT partition lookup (ErhaiFindPartitionByName) for linux_rootfs / macos_esp.
//   - Real args_file loader (ErhaiLoadEntryArgs) for Linux/EFI entries.
//   - Optional macos_nvram boot_guard integration (gracefully disabled when macos_nvram is absent).
// Still strictly read-only on PMIC:
//   - Android and Fastboot actions return EFI_UNSUPPORTED until PMK8850 SDAM2 & reboot-reason
//     offsets are verified from live OPD2513 DTB.
#include "Internal.h"
#include <Protocol/BlockIo.h>
#include <Protocol/PartitionInfo.h>
#include "BootHandoff.h"
#include "ErhaiGuardStore.h"

typedef EFI_STATUS (EFIAPI *ICELAND_MENU_WDT_FN)(VOID);

typedef struct {
  UINT32               Revision;
  ICELAND_MENU_WDT_FN  CancelBdsTimer;
  ICELAND_MENU_WDT_FN  KickGunyahWdt;
} ICELAND_MENU_WDT_PROTOCOL;

STATIC ICELAND_MENU_WDT_PROTOCOL  *mWdtProto;
STATIC BOOLEAN                     mWdtLookedUp;
STATIC BOOLEAN                     mBdsTimerCancelled;
STATIC BOOLEAN                     mGuardReady;
STATIC struct boot_guard_io        mGuardIo;
STATIC struct boot_guard           mGuard;
STATIC UINT64                      mFailedMask;
STATIC BOOLEAN                     mCountedAttempt;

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

STATIC
BOOLEAN
EnsureGuard (
  VOID
  )
{
  if (!mGuardReady) {
    boot_guard_zero (&mGuard);
    if (!EFI_ERROR (ErhaiGuardInit (&mGuardIo))) {
      mGuardReady = TRUE;
      boot_guard_read (&mGuardIo, &mGuard);
    }
  }
  return mGuardReady;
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
  UniXNULog ("iceland: Android action disabled (awaiting verified PMK8850 SDAM2 offset)");
  return EFI_UNSUPPORTED;
}

EFI_STATUS
ErhaiBootActionFastboot (
  VOID
  )
{
  UniXNULog ("iceland: Fastboot action disabled (awaiting verified PMK8850 reboot-reason offset)");
  return EFI_UNSUPPORTED;
}

VOID
ErhaiApplyStage0Handoff (
  IN OUT UNIXNU_CONFIG  *Config
  )
{
  (VOID)Config;
  /* Phase 1B: no Stage 0 mailbox or SDAM2 access yet. */
}

UINT32
ErhaiGetInstalledOs (
  VOID
  )
{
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
  ErhaiMenuWatchdogKick ();
  mCountedAttempt = FALSE;
  if ((EntryId == NULL) || !EnsureGuard ()) {
    return;
  }
  if (AsciiStrCmp (EntryId, "linux") == 0) {
    (VOID)boot_guard_note_linux (&mGuardIo);
    mCountedAttempt = TRUE;
  } else if (AsciiStrCmp (EntryId, "macos") == 0) {
    (VOID)boot_record_entry_failure (&mGuardIo, EntryId, 0);
    mCountedAttempt = TRUE;
  }
  boot_guard_read (&mGuardIo, &mGuard);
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
  if (FailedIndex < 64U) {
    mFailedMask |= (1ULL << FailedIndex);
  }
  if ((Entry != NULL) && (Entry->Id != NULL)) {
    if (!mCountedAttempt && EnsureGuard ()) {
      (VOID)boot_record_entry_failure (&mGuardIo, Entry->Id, 0);
      boot_guard_read (&mGuardIo, &mGuard);
    }
    UniXNULog ("iceland: entry '%a' failed; returning to menu", Entry->Id);
  }
  mCountedAttempt = FALSE;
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
  if (Config->EntryCount <= 64U) {
    CONST CHAR8 *Ids[64];
    for (UINTN i = 0; i < Config->EntryCount; ++i) {
      Ids[i] = (Config->Entries[i].Id != NULL) ? Config->Entries[i].Id : "";
    }
    (VOID)EnsureGuard ();
    struct boot_auto_target Target = boot_select_auto_target (
                                       Ids,
                                       (unsigned)Config->EntryCount,
                                       (unsigned)Config->DefaultIndex,
                                       mFailedMask,
                                       &mGuard,
                                       0,
                                       ErhaiGetInstalledOs ()
                                       );
    if (Target.kind == BOOT_AUTO_ENTRY) {
      *OutIndex = Target.entry_index;
      return TRUE;
    }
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
  EFI_HANDLE  *Handles = NULL;
  UINTN        Count = 0;
  EFI_HANDLE   Found = NULL;

  if ((Name == NULL) || (Name[0] == '\0')) {
    return NULL;
  }
  if (EFI_ERROR (gBS->LocateHandleBuffer (ByProtocol, &gEfiPartitionInfoProtocolGuid, NULL, &Count, &Handles))) {
    return NULL;
  }
  for (UINTN i = 0; (i < Count) && (Found == NULL); ++i) {
    EFI_PARTITION_INFO_PROTOCOL *Info = NULL;
    if (EFI_ERROR (gBS->HandleProtocol (Handles[i], &gEfiPartitionInfoProtocolGuid, (VOID **)&Info)) ||
        (Info->Type != PARTITION_TYPE_GPT))
    {
      continue;
    }
    UINTN j = 0;
    while ((Name[j] != '\0') && (j < ARRAY_SIZE (Info->Info.Gpt.PartitionName)) &&
           (Info->Info.Gpt.PartitionName[j] == (CHAR16)(UINT8)Name[j]))
    {
      ++j;
    }
    if ((Name[j] == '\0') &&
        ((j == ARRAY_SIZE (Info->Info.Gpt.PartitionName)) || (Info->Info.Gpt.PartitionName[j] == L'\0')))
    {
      Found = Handles[i];
    }
  }
  FreePool (Handles);
  return Found;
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
  VOID        *Raw = NULL;
  UINTN        RawSize = 0;
  EFI_STATUS   Status;

  if (OutOptions == NULL) {
    return EFI_INVALID_PARAMETER;
  }
  *OutOptions = NULL;
  if ((Volume == NULL) || (ArgsFile == NULL)) {
    return EFI_INVALID_PARAMETER;
  }

  Status = UniXNUReadFile (Volume, ArgsFile, &Raw, &RawSize);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  CONST CHAR8 *Text = (CONST CHAR8 *)Raw;
  UINTN Len = RawSize;
  while ((Len > 0) && ((Text[Len - 1] == '\r') || (Text[Len - 1] == '\n') || (Text[Len - 1] == ' ') || (Text[Len - 1] == '\t') || (Text[Len - 1] == '\0'))) {
    --Len;
  }

  UINTN ExtraLen = (ExtraArgs != NULL) ? StrLen (ExtraArgs) : 0;
  UINTN TotalChars = Len + ((ExtraLen > 0 && Len > 0) ? 1 : 0) + ExtraLen;
  CHAR16 *Out = AllocateZeroPool ((TotalChars + 1) * sizeof (CHAR16));
  if (Out == NULL) {
    FreePool (Raw);
    return EFI_OUT_OF_RESOURCES;
  }
  UINTN Pos = 0;
  for (UINTN i = 0; i < Len; ++i) {
    CHAR8 Ch = Text[i];
    Out[Pos++] = ((Ch == '\r') || (Ch == '\n')) ? L' ' : (CHAR16)(UINT8)Ch;
  }
  if ((ExtraLen > 0) && (Len > 0)) {
    Out[Pos++] = L' ';
  }
  if (ExtraLen > 0) {
    CopyMem (Out + Pos, ExtraArgs, ExtraLen * sizeof (CHAR16));
    Pos += ExtraLen;
  }
  Out[Pos] = L'\0';
  FreePool (Raw);
  *OutOptions = Out;
  return EFI_SUCCESS;
}
