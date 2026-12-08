# Public evidence handling — 2026-12-08

The [M1 documentation redaction manifest](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/verification/redaction-manifest.json) records original and public-copy SHA-256 values for documentation changed in this correction. Personal home-directory roots are replaced with `/redacted/home`, identified personal mailbox addresses with `[personal-email-redacted]`, and the unnecessary internal input-file inventory with a notice. These placeholders are not installation paths. Set your own checkout and state directories when reproducing a run.

Test outcomes, failed attempts, code/artifact hashes and scope limitations are unchanged. Historical checksum lists authenticate the original bytes, not redacted copies; use the manifest's `public_sha256` for changed current files. Unchanged evidence (including the Paperclip 35-check JSON) retains its original digest. Do not claim that redacted logs are byte-identical originals.

Git history and existing public snapshots still retain the old material. This correction reduces disclosure in the current documentation; it does not erase already published information. A history rewrite or repository-wide purge was not performed. No live credential leak was confirmed by the scoped review; that is not proof of absence. Credential-shaped test fixtures are not evidence of a valid credential. No credential was used or tested during this correction.

Only allowlisted synthetic results and reviewed evidence belong in public archives. Do not publish private service state directories, credentials, databases, raw service logs, personal input inventories or environment dumps. Use environment variable names and portable placeholders in new reports. This review is not a complete secret scan of Git history or a security certification.

The main branch has no matching personal paths in its tracked documentation in this scoped pass; its [local manifest](redaction-manifest.json) is empty. The 197 transformed files reside on the M1 delivery branch.
