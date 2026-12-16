-- Applied at every start: every statement is safe to run again.

CREATE TABLE IF NOT EXISTS identities (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    -- A name stays taken after its identity leaves, so it is never given to anyone else.
    name text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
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
       AND NOT EXISTS (SELECT 1 FROM identities WHERE id = NEW.answerable AND kind = 'person') THEN
        RAISE EXCEPTION 'an agent answers to a listed person';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER answerable_is_a_person BEFORE INSERT OR UPDATE ON identities
    FOR EACH ROW EXECUTE FUNCTION answerable_is_a_person();

CREATE TABLE IF NOT EXISTS channels (
    id text PRIMARY KEY,
    description text NOT NULL DEFAULT '',
    listed boolean NOT NULL DEFAULT false,
    opened_by uuid NOT NULL REFERENCES identities (id),
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    last_seq bigint NOT NULL DEFAULT 0
);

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

-- Channel.leave keeps an owner in every channel with members, and closes one without. This does the same for
-- channels left by a server that didn't.
UPDATE members SET owner = true FROM (
    SELECT DISTINCT ON (channel) channel, identity FROM members m WHERE left_at IS NULL
    AND NOT EXISTS (SELECT 1 FROM members o WHERE o.channel = m.channel AND o.left_at IS NULL AND o.owner)
    ORDER BY channel, joined_at, identity) longest
WHERE members.channel = longest.channel AND members.identity = longest.identity;

UPDATE channels SET closed_at = now() WHERE closed_at IS NULL
    AND NOT EXISTS (SELECT 1 FROM members WHERE channel = channels.id AND left_at IS NULL);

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

CREATE OR REPLACE FUNCTION messages_are_only_added() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'messages are only ever added to a channel';
END $$;

CREATE OR REPLACE TRIGGER messages_are_only_added BEFORE UPDATE OR DELETE ON messages
    FOR EACH ROW EXECUTE FUNCTION messages_are_only_added();

-- The record of every attempt to post, under the name its sender gave it. The name is kept as a hash, so that any
-- string can be one.
CREATE TABLE IF NOT EXISTS attempts (
    sender uuid NOT NULL REFERENCES identities (id),
    name_hash text NOT NULL,
    channel text NOT NULL,
    state text NOT NULL CHECK (state IN ('accepted', 'refused')),
    reason text,
    message uuid REFERENCES messages (id),
    at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sender, name_hash),
    CHECK ((state = 'refused') = (reason IS NOT NULL)),
    CHECK ((state = 'accepted') = (message IS NOT NULL))
);

-- Attempts recorded before they had a table of their own, when an attempt and its message shared one id.
DO $$
BEGIN
    IF to_regclass('posts') IS NOT NULL THEN
        INSERT INTO attempts (sender, name_hash, channel, state, reason, message, at)
            SELECT sender, encode(sha256(convert_to(id::text, 'UTF8')), 'hex'), channel, state, reason,
                   CASE WHEN state = 'accepted' THEN id END, at
            FROM posts ON CONFLICT DO NOTHING;
    END IF;
END $$;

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

-- Where the person said the client runs, to tell it from another with the same name. Empty when they didn't say.
ALTER TABLE oauth_approvals ADD COLUMN IF NOT EXISTS runs_on text NOT NULL DEFAULT '';

-- Codes and tokens are kept only as hashes, and a code or refresh token is deleted when it is used.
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
    expires_at timestamptz NOT NULL
);

-- Tokens issued before approvals were kept get one approval for each client and identity, withdrawn if the client
-- had revoked its latest access token. Their old columns stay, no longer required, because the server being
-- replaced still reads them until this one takes over.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
               AND table_name = 'oauth_tokens' AND column_name = 'approval') THEN
        RETURN;
    END IF;
    INSERT INTO oauth_approvals (client_id, identity, withdrawn_at)
        SELECT client_id, identity, CASE WHEN
            (array_agg(revoked ORDER BY expires_at DESC) FILTER (WHERE kind = 'access'))[1] THEN now() END
        FROM oauth_tokens GROUP BY client_id, identity;
    DELETE FROM oauth_tokens WHERE revoked;
    ALTER TABLE oauth_tokens ADD COLUMN approval uuid REFERENCES oauth_approvals (id);
    UPDATE oauth_tokens t SET approval = a.id FROM oauth_approvals a
        WHERE a.client_id = t.client_id AND a.identity = t.identity;
    ALTER TABLE oauth_tokens ALTER COLUMN approval SET NOT NULL,
        ALTER COLUMN client_id DROP NOT NULL, ALTER COLUMN identity DROP NOT NULL;
    DELETE FROM oauth_codes;
    ALTER TABLE oauth_codes ADD COLUMN approval uuid NOT NULL REFERENCES oauth_approvals (id),
        ALTER COLUMN client_id DROP NOT NULL, ALTER COLUMN identity DROP NOT NULL;
END $$;
