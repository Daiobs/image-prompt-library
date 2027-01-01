# Backup and Restore

Image Prompt Library is local-first. The active library contains the SQLite database and library-managed media; app-owned OAuth credentials, provider configuration, and local device-login/session state live outside it.

## Before backup or restore

Stop the app first. Backup and restore share a library operation lock with the running app, so the command fails closed if another app, backup, or restore process is using that library.

- Windows: `image-prompt-library stop`
- macOS service: `image-prompt-library service stop`
- Foreground macOS/Linux: press `Ctrl-C` in the terminal that is running the app

The commands do not automatically stop or restart the app because doing so could interrupt generation work without consent.

## Supported commands

Create a timestamped archive in the configured `BACKUP_DIR`:

```bash
image-prompt-library backup
```

Choose an exact path outside the active library:

```bash
image-prompt-library backup --output /safe/place/image-prompt-library-backup.tar.gz
```

Validate an archive without changing the active library:

```bash
image-prompt-library verify-backup /safe/place/image-prompt-library-backup.tar.gz
```

Restore after verification:

```bash
image-prompt-library restore /safe/place/image-prompt-library-backup.tar.gz --yes
```

Source checkouts may continue to use `./scripts/backup.sh`; it is now a compatibility wrapper around the same portable backup engine.

## Export original images into a single folder

Finish or check outstanding generation jobs, then close the app. From a source checkout with the locked dependencies installed, specify the existing Library and **a new folder outside it**. The output parent must already exist. Use local paths without links or junctions.

```sh
.venv/bin/python scripts/library-archive.py export-originals --library "/path/to/Library" --output "/path/to/new-originals"
```

On Windows use `.\.venv\Scripts\python.exe`. Add `--include-archived` to include archived items. The command takes the same lock as backup and reads registered result and reference images of visible Library items. It skips trash, thumbnails, standalone Gallery jobs and unregistered files. It never downloads a remote URL.

- Files keep their exact bytes, including any embedded metadata. Check this metadata before sharing. Each unique file is named with its full SHA-256 and detected extension. The final counts distinguish duplicate records and originals without an older stored hash.
- The command checks PNG, JPEG, WebP and GIF originals up to 64 MiB and 20 million pixels. A missing source, a mismatched stored hash or an unsafe path stops the export. An image error identifies the SQLite image row number.
- Only a successful exit confirms completion. A partial folder can contain `.export-incomplete` and previously copied files. Keep the original Library intact, check the error, then retry into another new folder. Existing files are never overwritten.

Use a [portable backup](#supported-commands) to retain prompts, relationships, job history and recovery records. The image folder alone cannot restore a Library.

## Repair one damaged result receipt

If backup reports an invalid recovery record, keep the original files. Use the
job ID and kind from the error. The kind is `local` for `local-result.json`
or `native` for `native-final.json`. Stop the app first and choose a trusted
portable backup that still contains that exact receipt. A database snapshot
alone cannot supply it. Allow temporary disk space for a full archive check.

```bash
image-prompt-library repair-receipt /safe/place/backup.tar.gz --job JOB_ID --kind local
```

This checks the archive, current task, existing marker and original image
without replacing anything. Only after a successful check, repeat the same
command with the full `--yes` flag to repair unreadable JSON or missing
top-level fields. Abbreviations are rejected. Differences in nested value
types, including integers written as decimals or booleans, require inspection.
It preserves the damaged bytes beside the library as `.receipt-original-*`.
Keep that file private and restrict access to the parent directory. It stays
outside future library archives, including when the library path ends in
`..`. If a previous repair left a private original or a receipt-check
directory inside the library, backup stops. Preserve those files privately
and investigate before sharing any earlier archives.

Repair compares the original Agent request, tool slot and retry lineage with
the current library. A missing or changed mapping blocks repair. A Native
backup taken before the first job insert can still be used if the original
request and any subsequently created job and mapping match the receipt.
An independently authorized image retry retains its own stop boundary.
For Native results, repair checks both the backup and the live library.
An explicit failed or incomplete outcome on that execution blocks repair,
including batch items and standalone retries. A failed source does not invalidate
a separately authorized retry. A pre-insert receipt also requires agreement
between the request's output IDs, job mappings and image count, with capacity
for any missing job. Keep conflicting evidence for manual inspection.

The command only replaces the marker. Run backup again and use
[local result recovery](LOCAL_RESULT_RECOVERY.md) for the original task.
No generation request is sent. If the receipt is absent, evidence conflicts,
the image changed, or the task was stopped, preserve the files for manual
inspection. Do not regenerate or delete the receipt to get past a backup error.

## Portable archive contract

The `.tar.gz` archive has a fixed, versioned layout:

- `manifest.json`
- `library/db.sqlite`
- `library/originals/**`
- `library/thumbs/**`
- `library/previews/**`
- `library/generation-results/**`
- `library/generation-references/**`
- `library/import-staging/` files individually claimed by pending import drafts in version 2

The manifest records the archive format version, app version, required storage roots, SQLite migration ledger, and every file's relative path, size, and SHA-256. Paths never contain the local library location, machine username, or hostname. Empty storage roots are recreated during restore.

Libraries with pending local draft images use archive format 2. The five permanent storage roots stay the same. Backup reads only the `staged_path` entries needed for pending imports. Shared images are included once. The archive excludes unrelated staging files and images belonging only to accepted, discarded or duplicate drafts. Remote URLs and original source paths remain descriptive. The app checks the same image format, size and pixel limits used during import, rejects redirected paths and links, and verifies any SHA-256 already recorded in the draft.

Repository imports derive the staged filename from the original bytes and decoded image format. For example, a JPEG named `photo.jfif` gets a `.jpg` staging name without re-encoding. Existing `.jfif` drafts remain readable. Replace unsupported or damaged images in the source repository before importing them.

If an old pending draft blocks backup, restore the original staged bytes when possible. Otherwise, while the app is running, inspect `GET /api/import-drafts?status=staged` and review the affected draft by ID. To explicitly retire that draft, use `POST /api/import-drafts/{draft_id}/discard?confirmed=true`. This keeps its history and local files. Future archives omit any staged file that no other pending draft needs. Keep a separate copy of the source before retiring the draft. Stop the app again before backup.

If a draft image is already missing at backup time, the manifest lists its relative path in `missing_import_images`. Backup, verification and restore warn about these omissions. The affected draft retains its original record and needs the missing image before it can be accepted. Check the source material and keep any earlier recovery copies. A changed digest, unsafe path, or an image disappearing during backup prevents publication.

Libraries without pending local draft images continue to use format 1. Earlier format 1 archives may contain draft records without their staged images. Verification and restore report this limitation while preserving the rest of the library. Use this release or a newer compatible release to read format 2 archives.

Backup and verification also compare file content with recorded SHA-256 values for originals, generation results, Agent assets and frozen references. Older files without a registered digest still undergo path, presence and manifest checks. A frozen copy remains required even after its source is discarded. A source path kept only for provenance can refer to a removed file.

Generation and save receipts retain the SHA-256 digests of the submission ID and request. Interrupted saves can carry the same pair alongside the internal save lease. Archive checks reject raw submission IDs, malformed digest pairs and additional fields in the lease.

SHA-256 detects accidental corruption; it is not a signature. Someone who can deliberately rewrite an archive can also rewrite its manifest.

Backup uses SQLite's snapshot API rather than copying a potentially live `db.sqlite` byte-for-byte. It validates SQLite integrity, foreign keys, migrations, library-owned media references, paths, links, file types, and size limits before publishing the archive. A handled write or validation failure never publishes a partial archive under the requested final name. On POSIX, both the in-progress and final archive are created owner-only (`0600`); on Windows, choose a backup directory whose ACL is private to the intended account.

## Safe restore behavior

Restore validates the complete archive and extracts it into a fresh sibling staging directory before touching the active library. Validation reads the gzip stream through its CRC and size trailer, so truncated or container-corrupt archives fail before restore. It also rejects unsupported format versions, old manifest-less archives, checksum mismatches, unknown or divergent database migrations, absolute or traversing paths, links, special files, duplicate/case-conflicting names, extra payload files, and missing referenced media.

If the archived database is an older known migration prefix, only the staged copy is migrated. The active library remains unchanged if validation or migration fails.

Restore also holds unfinished automated work in the staged database. A request that was waiting at backup time might have been billed or completed later. On the restored copy, generation and Agent requests are marked as uncertain, as are pending or running capture organization and automatic Gallery title jobs. Check the original provider history before authorizing fresh work. A normal restart of the live library still processes its queue. Manual uploads remain local.

Valid pending image receipts are restored with their original bytes. Startup can finish local registration on the same task without contacting a provider. Native receipts are retired after matching registration. Discard stops if remaining evidence cannot be verified and safely cleared. Preserve the files for review if verification fails.

After successful validation, restore over an existing library:

1. renames the current library to a sibling named like `.ImagePromptLibrary.pre-restore-<timestamp>-<id>`;
2. renames the staged library into the configured active path; and
3. leaves the preserved pre-restore library in place for manual removal after review.

On a local Windows drive, a reader can briefly prevent the second rename.
Restore can retry that rename up to twice under the same lock. Before each
retry it checks the staged file list, sizes and SHA-256 hashes against the
verified archive, including pending import images. This can take time for
large libraries. The database may have been upgraded, so restore checks its
identity and metadata separately. A retry requires stable paths and a vacant
destination. A changed or unreadable file stops the retry.
It never repeats extraction, migration, or the move of the original library.

If publication fails, restore attempts to put the preserved original back
when the active path is vacant. If that fails or a different directory has
appeared, keep the original at the reported preservation path. When cleanup
also fails, the message includes the remaining staging path and the outcome
of the switch. If the message says the restored library was published, check
the active library before considering another restore.

On a fresh machine, restore may publish directly to a configured active-library path that does not exist yet. There is no previous library to preserve in that case. Its parent directory must be writable, and the same credential-path boundary still applies.

The two renames cannot guarantee recovery from sudden power loss. If power
fails during the switch and the active path is missing, keep both the sibling
`.pre-restore-*` and `.restore-*` directories. Check their contents and
restore the original path manually before adding new items or retrying.

Archives made by the former `backup.sh` format have no manifest, use machine-dependent paths, and omit generation storage. They are deliberately rejected rather than guessed at. Keep them for manual recovery, or open the old library with the current app stopped and create a new portable backup.

## Privacy boundary

OAuth tokens, provider config, device-login/session state, logs, installer state, and `BACKUP_DIR` are outside the payload allowlist and are not traversed. The same credential-path boundary used at app startup rejects `IMAGE_PROMPT_LIBRARY_AUTH_PATH` or `IMAGE_PROMPT_LIBRARY_CONFIG_PATH` if either resolves inside the active library.

This is an allowlist, not a content scrubber. Prompts, notes, generation history, provenance, imported source paths, and other values deliberately stored in `db.sqlite` remain in the private recovery archive. Do not put secrets in library content, do not publish backup archives, and keep them outside both the repository and active library.

There is no in-app Restore button in this milestone: replacing the database from the process that owns it would undermine the offline safety boundary. Cloud backup, cloud sync, accounts, arbitrary archive import, library merging, scheduling, encryption, and incremental backup remain out of scope.
