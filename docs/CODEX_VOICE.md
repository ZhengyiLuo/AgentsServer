# Codex live voice

Desktop clients check `capabilities.codex_voice_v1.available`. Voice needs a
native Codex app-server with the experimental realtime and thread settings
methods, a compatible signed-in account, and an active Codex chat. A named
account uses that profile's own manager. Custom Responses endpoints and
exec-only configurations cannot open calls.

Connect to `/api/sessions/{session_id}/voice/ws` with the
`agentsdock.voice.v1` subprotocol and a single `agentsdock-token.` protocol
containing the unpadded base64url-encoded native token. The server selects
only the fixed voice protocol. URL credentials, cookies, browser headers and
alternate authorization headers are rejected.

Send one `{"type":"start","sdp":"…"}` audio offer. The server returns
`{"type":"answer","sdp":"…"}` from the selected thread's native WebRTC session.
Audio flows between the desktop and provider. AgentsServer forwards captions
as `transcript` events with `role` (`user` or `assistant`), `item_id`, `text` and
`final`. Append partial text to its item and replace it with the full text on
completion. Captions are live. Codex retains its native history, which can
include transcripts. AgentsServer skips internal realtime delegation wrappers
during history import.

Send `{"type":"stop"}` or disconnect to end the call. The server emits
`closed` on normal completion or `error` with a public `message` on failure.
Only one call can own a chat at a time. The call stays on the current thread
while a task runs. A voice delegation that starts native work gets the usual
approval, Stop and timeline controls. The delegated task shows the spoken
request when its input matches the latest user transcript. Ending the call
leaves the delegated task running until it finishes or the user stops it separately.

## Account voice

When `codex_voice_v1.account_settings` is true, native clients can use
`GET /api/sessions/{session_id}/voice/settings` to read
`{"selected":"…","voices":[{"id":"…","name":"…"}]}`. An explicit
`POST` to the same path with `{"voice":"…"}` selects a listed voice for
the entire Codex account. These routes require a native token header and
do not create a thread. The account can change between operations. Refresh
the list if the selected account or provider connection changes.
