# Public evidence handling — 2026-12-08

The [redaction manifest](redaction-manifest.json) records original and public-copy SHA-256 values for documentation changed in this correction. Personal home-directory roots are replaced with `/redacted/home`, identified personal mailbox addresses with `[personal-email-redacted]`, and the unnecessary internal input-file inventory with a notice. These placeholders are not installation paths. Set your own checkout and state directories when reproducing a run.

Test outcomes, failed attempts, code/artifact hashes and scope limitations are unchanged. Historical checksum lists authenticate the original bytes, not redacted copies; use the manifest's `public_sha256` for changed current files. Unchanged evidence (including the Paperclip 35-check JSON) retains its original digest. Do not claim that redacted logs are byte-identical originals.

Git history and existing public snapshots still retain the old material. This correction reduces disclosure in the current documentation; it does not erase already published information. A history rewrite or repository-wide purge was not performed. No live credential leak was confirmed by the scoped review; that is not proof of absence. Credential-shaped test fixtures are not evidence of a valid credential. No credential was used or tested during this correction.

Only allowlisted synthetic results and reviewed evidence belong in public archives. Do not publish private service state directories, credentials, databases, raw service logs, personal input inventories or environment dumps. Use environment variable names and portable placeholders in new reports. This review is not a complete secret scan of Git history or a security certification.

## Development checkout

A [second pass](redaction-r1.json) replaces the pytest temporary-directory username in 28 historical log files as stored at `ad86b4a`. For files in both manifests, use the second pass last. No test outcome has changed. These substitutions apply to the development tree. Ancestor commits and bundles that contain them still include the original paths.
