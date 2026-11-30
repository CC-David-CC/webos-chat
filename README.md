# WebOS Chat local prototype

Serve this directory over loopback and open http://127.0.0.1:8782 in a browser.

```sh
python3 -m http.server 8782 --bind 127.0.0.1
```

Open two tabs using the same browser profile. Choose Alex Morgan in one and Casey Ellis in the other. Open a DM with the other person from the recipient picker, or switch to # writing. Jordan Lane can see # general. Anon gets the sign-in screen.

IndexedDB keeps conversations, membership, ordered messages and each demo account’s read position under the local origin. BroadcastChannel updates the other tabs when a message arrives. Demo account selection and the current conversation live in session storage. The demo uses synthetic identities and serves static files. Real WebOS sign-in, cross-device delivery and file sharing are described in the parent WebOS Chat plan.

## Registered WebOS Chat

The existing desktop mounts `registered.mjs` from the viewer build with
`--webos-chat enabled`. The backend opts in with `WEBOS_REGISTERED_CHAT=1`.
Chat uses the signed account gateway for search, contacts and messages. Its
same-origin stream at `POST /api/chat/live` sends account-specific revision
notices. Browsers fetch new messages through the signed gateway.

The SQLite configuration creates `chat-state/chat.sqlite3` under its private state root.
The file stores display names, friendships, conversation membership, messages
and each member's read position. It reads enabled accounts and active sessions
from WebOS Accounts. The two stores remain separate. Keep Chat state with the
backed-up WebOS private state.

Run the backend tests with the WebOS Storage package on `PYTHONPATH`.

```sh
python -m unittest discover -s tests -v
```

### PostgreSQL conversion and history

The migrations under `server/migrations` convert registered Chat on PostgreSQL 16. The WebOS identity and management schemas supply immutable subjects, session revocation and the account retirement queue.

A direct conversation has two candidate keys, its UUID and its ordered pair of immutable subjects. Each participant is derived from that pair. A message has its own numeric ID and its sender's per-conversation retry key. The read position and departure are independent facts keyed by conversation and participant. A foreign key confines the read cursor to a message in the same conversation. Profile names, friendships and change revisions have separate lifetimes. The message counter preserves IDs previously allocated to deleted messages.

Apply 001 and 002 as the schema owner. Apply 003 with the dedicated Chat and renewal role names. The Chat role can read one page for an active registered session and a conversation that belongs to its subject. The renewal role can retire a disabled subject in the Accounts retirement queue. Its receipt makes retries safe. When one participant retires, the other keeps both sides of the transcript. When both retire, the conversation is removed.

On the stopped gateway, run the converter with the migration owner's private libpq service. It derives the source issuer from the retained gateway signing key. Rehearsal rolls back all target writes. Commit rereads and compares all eight original relations and the message high-water mark. A matching snapshot is safe to run again.

```sh
python3 server/migrations/migrate_chat.py rehearse --state-root /private/gateway --migration-service chat_migration
python3 server/migrations/migrate_chat.py commit --state-root /private/gateway --migration-service chat_migration
```

With PostgreSQL Accounts, pass `--postgres-chat-service` and keep `WEBOS_REGISTERED_CHAT=1`. The gateway binds the dedicated role to the issuer database and key. Migrations 004 through 007 add Unicode directory search, profiles, friendship commands, direct messages, read receipts, revision notifications and the retirement-work queue. Apply 006 with `chat_role` and 007 with `renewal_role`. The renewal worker archives Chat for a disabled account queued by Accounts. Other service acknowledgements retain their own lifetimes.

On an existing Chat volume, commit its source conversion first. With the gateway stopped and its PostgreSQL issuer active, run `python3 server/migrations/activate_gateway.py --state-root /private/gateway --issuer-dir /private/issuer --chat-service chat_runtime`. This verifies the source digest against the Chat database, archives the old writer directory and records the binding. A new Chat installation can start with an empty Chat database. Rollback uses the preceding matching gateway volume and database checkpoint together.

To include the PostgreSQL tests in the test run, set `WEBOS_CHAT_TEST_DSN` to a disposable QA database containing the migrations, with `webos_qa_chat` and `webos_qa_renewal` as the two grantees. Use a fixture administrator that can assume those roles. The tests roll back their synthetic users and conversations.
