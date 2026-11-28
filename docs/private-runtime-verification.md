# Private Android runtime verification

Use `verify-private-android-runtime.yml` on `main` to test the exact signed APKs
and AAB from an owner-created draft release. This workflow does not build, sign,
or publish an application. Its normal Android matrix and public runtime reports
are retained.

Only the owner/main preparation job receives draft-download write access. It
verifies the selected asset IDs, source ancestry, sizes, and dispatch hashes,
then encrypts the four files and bound request using GnuPG AES256 with mandatory
integrity protection. The public Actions transfer artifact contains only
`signed-inputs.gpg`. Plaintext inputs never enter an uploaded artifact.

`FINAL_RUNTIME_TRANSFER_KEY` is a separate 256-bit random transfer password,
encoded as 64 lowercase hexadecimal characters and stored as an Actions secret.
It is unrelated to either production signing key. Configure it without writing
its value into repository files, command arguments, logs, or reports. Only
configuration validation, encryption, and decryption steps receive the secret;
the emulator/app execution step receives no download token or transfer password.

Read-only consumers authenticate the envelope before extraction and check the
repository, workflow commit, run ID, producer attempt, original dispatch inputs,
source ancestry, and every original file hash. Runtime signature and derived-AAB
payload checks remain independent. Earlier successful preparation attempts may
be reused when rerunning a failed job in the same run. Cross-run replay,
plaintext legacy artifacts, wrong keys, corruption, and changed inputs fail
closed. Rotating the password or expiry of the one-day encrypted artifact
requires a fresh full dispatch instead of a consumer-only rerun.

The optional `transfer_only` input verifies download, encryption, transfer,
decryption, and original-byte/source checks without executing an emulator or
claiming app-runtime acceptance. Its reports explicitly identify that scope.
Leave it false for the normal Android matrix. The CI workflow's optional
`runtime_transfer_checks` dispatch runs the affected key-free harness suite;
normal CI and application checks remain the default.

The old `verify-final-android-runtime.yml` is a fail-closed tombstone and must
remain disabled in GitHub. Disabling it also blocks historical reruns while
preserving their runs and runtime reports. Do not re-enable it to test a draft.

Temporary plaintext exists only on trusted ephemeral GitHub runners and is not
secure-erased. Public reports must contain synthetic test content and sanitized
failure categories, never user media, credentials, or signed input payloads.
Encryption protects public downloads; it does not protect against a compromised
trusted runner or repository administrator.
