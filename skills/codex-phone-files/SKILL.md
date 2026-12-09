---
name: codex-phone-files
description: Deliver specific files to the current conversation in the paired Codex Remote mobile control panel when the user asks to send or download deliverables on their phone. Use for an explicit file handoff, including a request to send selected outputs once the work finishes.
---

# Share files with the phone

Wait until the requested deliverables are complete. From Ubuntu, run `codex-phone share -- /path/to/file` for the exact files requested by the user. You can pass multiple file paths. Quote paths with spaces and use the original local files. The command associates them with the conversation using `CODEX_THREAD_ID`. If that variable is unavailable, use `--thread` with the verified current conversation ID.

The registered attachments appear in the mobile conversation with upload progress and a download control. Tell the user the files were registered for transfer when the command succeeds. Upload itself runs asynchronously.

When a mobile prompt includes received local paths, use those paths to read the supplied files and carry out the requested task. Follow the user's instructions for any resulting deliverables.
