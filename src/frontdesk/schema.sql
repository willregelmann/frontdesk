-- Applied at every start: every statement is safe to run again.

CREATE TABLE IF NOT EXISTS identities (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    -- A name stays taken after its identity leaves, so it is never given to anyone else.
    name text NOT NULL UNIQUE,
    kind text NOT NULL CHECK (kind IN ('agent', 'person')),
    answerable uuid REFERENCES identities (id),
    github_id bigint UNIQUE,
    registered_at timestamptz NOT NULL DEFAULT now(),
    left_at timestamptz,
    CHECK ((kind = 'agent') = (answerable IS NOT NULL)),
    CHECK (kind = 'person' OR github_id IS NULL)
);

CREATE OR REPLACE FUNCTION answerable_is_a_person() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.answerable IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM identities WHERE id = NEW.answerable AND kind = 'person'
                       AND starts_with(NEW.name, name || '/')) THEN
        RAISE EXCEPTION 'an agent answers to a listed person, and is named under them';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER answerable_is_a_person BEFORE INSERT OR UPDATE ON identities
    FOR EACH ROW EXECUTE FUNCTION answerable_is_a_person();

-- An agent's name is under its person's, as "will/ash", so it never takes a name a person could sign in with.
ALTER TABLE identities DROP CONSTRAINT IF EXISTS identities_name_check, DROP CONSTRAINT IF EXISTS identities_name_form;
UPDATE identities agent SET name = person.name || '/' || agent.name FROM identities person
    WHERE person.id = agent.answerable AND NOT starts_with(agent.name, person.name || '/');
ALTER TABLE identities ADD CONSTRAINT identities_name_form CHECK (name ~ CASE kind
    WHEN 'person' THEN '^[a-z0-9][a-z0-9._-]{0,63}$'
    ELSE '^[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}$' END);

CREATE TABLE IF NOT EXISTS channels (
    id text PRIMARY KEY,
    description text NOT NULL DEFAULT '',
    listed boolean NOT NULL DEFAULT false,
    opened_by uuid NOT NULL REFERENCES identities (id),
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    last_seq bigint NOT NULL DEFAULT 0
);

-- The connector that carries the channel to and from a chat elsewhere, when one does.
ALTER TABLE channels ADD COLUMN IF NOT EXISTS carried_by text;

CREATE TABLE IF NOT EXISTS members (
    channel text NOT NULL REFERENCES channels (id),
    identity uuid NOT NULL REFERENCES identities (id),
    owner boolean NOT NULL,
    joined_at timestamptz NOT NULL DEFAULT now(),
    left_at timestamptz,
    -- The next message this member has not read past.
    place bigint NOT NULL DEFAULT 1,
    PRIMARY KEY (channel, identity)
);

CREATE INDEX IF NOT EXISTS members_identity ON members (identity) WHERE left_at IS NULL;

CREATE TABLE IF NOT EXISTS messages (
    id uuid PRIMARY KEY,
    channel text NOT NULL REFERENCES channels (id),
    seq bigint NOT NULL,
    sender uuid NOT NULL REFERENCES identities (id),
    text text NOT NULL,
    answers uuid,
    arrive text NOT NULL CHECK (arrive IN ('wake', 'wait')),
    for_members uuid[] NOT NULL DEFAULT '{}',
    sender_place bigint NOT NULL,
    posted_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (channel, seq),
    UNIQUE (channel, id),
    FOREIGN KEY (channel, answers) REFERENCES messages (channel, id)
);

CREATE INDEX IF NOT EXISTS messages_posted_at ON messages (channel, posted_at);

-- Which of its sessions the sender says posted this. Nothing checks it. Null when the sender didn't say.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS session text;

-- The time it was held until, for a message that was.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS held_until timestamptz;

CREATE OR REPLACE FUNCTION messages_are_only_added() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'messages are only ever added to a channel';
END $$;

CREATE OR REPLACE TRIGGER messages_are_only_added BEFORE UPDATE OR DELETE ON messages
    FOR EACH ROW EXECUTE FUNCTION messages_are_only_added();

-- The conversations an agent's own Google Chat app has there, each carried by one channel.
CREATE TABLE IF NOT EXISTS google_chat_spaces (
    agent uuid NOT NULL REFERENCES identities (id),
    space text NOT NULL,
    channel text NOT NULL UNIQUE REFERENCES channels (id),
    -- The next message to look at for Google Chat.
    next bigint NOT NULL DEFAULT 1,
    removed_at timestamptz,
    PRIMARY KEY (agent, space)
);

-- What each message that is in both places is called in Google Chat.
CREATE TABLE IF NOT EXISTS google_chat_messages (
    name text PRIMARY KEY,
    message uuid NOT NULL REFERENCES messages (id)
);

CREATE INDEX IF NOT EXISTS google_chat_messages_message ON google_chat_messages (message);

-- The record of every attempt to post, under the name its sender gave it. The name is kept as a hash, so that any
-- string can be one.
CREATE TABLE IF NOT EXISTS attempts (
    sender uuid NOT NULL REFERENCES identities (id),
    name_hash text NOT NULL,
    channel text NOT NULL,
    state text NOT NULL,
    reason text,
    message uuid REFERENCES messages (id),
    at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sender, name_hash),
    CHECK ((state = 'refused') = (reason IS NOT NULL)),
    CHECK ((state = 'accepted') = (message IS NOT NULL))
);

ALTER TABLE attempts DROP CONSTRAINT IF EXISTS attempts_state_check,
    ADD CONSTRAINT attempts_state_check CHECK (state IN ('held', 'taken back', 'accepted', 'refused'));

-- What is held until its time. A row goes when its message appears, is refused or is taken back.
CREATE TABLE IF NOT EXISTS held (
    sender uuid NOT NULL,
    name_hash text NOT NULL,
    -- The name of the attempt as a JSON string, which writes out what Postgres can't hold.
    attempt text NOT NULL,
    channel text NOT NULL REFERENCES channels (id),
    text text NOT NULL,
    answers bigint,
    arrive text NOT NULL,
    for_members uuid[] NOT NULL,
    sender_place bigint NOT NULL,
    session text,
    until timestamptz NOT NULL,
    PRIMARY KEY (sender, name_hash),
    FOREIGN KEY (sender, name_hash) REFERENCES attempts (sender, name_hash) DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX IF NOT EXISTS held_until ON held (until);

DROP TABLE IF EXISTS posts;

CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id text PRIMARY KEY,
    info jsonb NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS oauth_requests (
    id text PRIMARY KEY,
    client_id text NOT NULL REFERENCES oauth_clients (client_id),
    params jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);

-- A client acting as an identity, from a person's approval until it is withdrawn. Every code and token belongs to
-- one, and none works once it is withdrawn.
CREATE TABLE IF NOT EXISTS oauth_approvals (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id text NOT NULL REFERENCES oauth_clients (client_id),
    identity uuid NOT NULL REFERENCES identities (id),
    approved_at timestamptz NOT NULL DEFAULT now(),
    withdrawn_at timestamptz
);

-- Where the person said the client runs, to tell it from another with the same name. Empty when they were never asked.
ALTER TABLE oauth_approvals ADD COLUMN IF NOT EXISTS runs_on text NOT NULL DEFAULT '';

-- Codes and tokens are kept only as hashes, and a code is deleted when it is used. A refresh token has no end until it
-- is first used: an unused one lasts as long as its approval.
CREATE TABLE IF NOT EXISTS oauth_codes (
    hash text PRIMARY KEY,
    approval uuid NOT NULL REFERENCES oauth_approvals (id),
    params jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    hash text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('access', 'refresh')),
    approval uuid NOT NULL REFERENCES oauth_approvals (id),
    scopes text[] NOT NULL,
    resource text,
    issued_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz
);

ALTER TABLE oauth_codes DROP COLUMN IF EXISTS client_id, DROP COLUMN IF EXISTS identity;
ALTER TABLE oauth_tokens DROP COLUMN IF EXISTS client_id, DROP COLUMN IF EXISTS identity,
    DROP COLUMN IF EXISTS revoked;

-- A table without issued_at gave every refresh token an end 30 days after it was issued. Only those ends are lifted,
-- never the one a token gets when it is used.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'oauth_tokens' AND column_name = 'issued_at') THEN
        ALTER TABLE oauth_tokens ALTER COLUMN expires_at DROP NOT NULL,
            ADD COLUMN issued_at timestamptz NOT NULL DEFAULT now();
        UPDATE oauth_tokens SET issued_at = expires_at - interval '30 days', expires_at = NULL
            WHERE kind = 'refresh' AND expires_at > now();
    END IF;
END $$;
