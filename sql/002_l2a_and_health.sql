-- ============================================================================
-- 002_l2a_and_health.sql — Lead-to-Account matching + CRM health score
-- ============================================================================

-- Free / personal mailbox providers. A contact on one of these never gets
-- auto-attached to an account by domain (gmail.com is not a customer).
CREATE TABLE IF NOT EXISTS free_email_domains (domain VARCHAR PRIMARY KEY);
INSERT OR IGNORE INTO free_email_domains VALUES
    ('gmail.com'), ('googlemail.com'), ('yahoo.com'), ('yahoo.co.uk'), ('hotmail.com'),
    ('outlook.com'), ('live.com'), ('msn.com'), ('icloud.com'), ('me.com'), ('aol.com'),
    ('proton.me'), ('protonmail.com'), ('gmx.com'), ('gmx.de'), ('zoho.com'), ('yandex.com'),
    ('mail.com'), ('fastmail.com'), ('hey.com'), ('rediffmail.com'), ('qq.com');

-- Lower-case, trim, and strip scheme / path / "www." from anything domain-like.
CREATE OR REPLACE MACRO clean_domain(d) AS
    nullif(regexp_replace(
        regexp_replace(lower(trim(d)), '^(https?://)?(www\.)?', ''),
        '[/?#].*$', ''), '');

-- Registrable root: mail.eu.acme.com -> acme.com, sales.acme.co.uk -> acme.co.uk.
-- Handles the common second-level ccTLD shapes (co.uk, com.au, co.in, org.uk ...).
CREATE OR REPLACE MACRO root_domain(d) AS
    CASE
        WHEN clean_domain(d) IS NULL THEN NULL
        WHEN regexp_matches(clean_domain(d), '\.(co|com|org|net|ac|gov|edu)\.[a-z]{2}$')
            THEN regexp_extract(clean_domain(d), '([^.]+\.[^.]+\.[a-z]{2})$', 1)
        ELSE regexp_extract(clean_domain(d), '([^.]+\.[^.]+)$', 1)
    END;

-- Brand label: acme.co.uk -> acme, acme.io -> acme. Used for cross-TLD matching.
CREATE OR REPLACE MACRO brand_label(d) AS split_part(root_domain(d), '.', 1);

CREATE OR REPLACE MACRO email_domain(e) AS clean_domain(split_part(trim(e), '@', 2));

-- ---------------------------------------------------------------------------
-- L2A candidates for every live contact that has no account.
--   match_type = exact_root   : email root domain == account root domain
--              = brand_label  : same brand on another TLD (acme.co.uk -> acme.com),
--                               only when exactly one live account has that brand
--              = free_email   : personal mailbox, left for a human
--              = no_match
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_l2a_candidates AS
WITH live_accounts AS (
    SELECT account_id, name, root_domain(domain) AS root, brand_label(domain) AS brand
    FROM crm_accounts
    WHERE NOT is_deleted AND merged_into IS NULL AND domain IS NOT NULL
),
orphans AS (
    SELECT contact_id, email,
           email_domain(email)              AS edomain,
           root_domain(email_domain(email)) AS eroot,
           brand_label(email_domain(email)) AS ebrand
    FROM crm_contacts
    WHERE NOT is_deleted AND merged_into IS NULL AND account_id IS NULL AND email LIKE '%@%'
),
brand_counts AS (
    SELECT brand, count(*) AS n, min(account_id) AS account_id FROM live_accounts GROUP BY brand
),
root_counts AS (
    SELECT root, count(*) AS n, min(account_id) AS account_id FROM live_accounts GROUP BY root
)
SELECT
    o.contact_id,
    o.email,
    o.edomain,
    CASE
        WHEN f.domain IS NOT NULL OR fr.domain IS NOT NULL THEN 'free_email'
        WHEN rc.n = 1 THEN 'exact_root'
        WHEN bc.n = 1 THEN 'brand_label'
        WHEN rc.n > 1 OR bc.n > 1 THEN 'ambiguous'
        ELSE 'no_match'
    END AS match_type,
    CASE
        WHEN f.domain IS NOT NULL OR fr.domain IS NOT NULL THEN NULL
        WHEN rc.n = 1 THEN rc.account_id
        WHEN bc.n = 1 THEN bc.account_id
    END AS matched_account_id
FROM orphans o
LEFT JOIN free_email_domains f  ON f.domain  = o.edomain
LEFT JOIN free_email_domains fr ON fr.domain = o.eroot
LEFT JOIN root_counts  rc ON rc.root  = o.eroot
LEFT JOIN brand_counts bc ON bc.brand = o.ebrand;

-- ---------------------------------------------------------------------------
-- CRM health. Each component is 0..1; the score is their weighted mean x 100.
-- Duplicate rate is measured by exact normalized identity (email, or
-- full name + account) so it is cheap enough to run on every page load.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW v_crm_health AS
WITH live AS (
    SELECT * FROM crm_contacts WHERE NOT is_deleted AND merged_into IS NULL
),
norm AS (
    SELECT contact_id,
           regexp_replace(lower(trim(split_part(email, '@', 1))), '\+.*$', '')
               || '@' || coalesce(email_domain(email), '') AS email_key,
           lower(trim(first_name)) || ' ' || lower(trim(last_name)) || '|' || coalesce(account_id, '?') AS name_key
    FROM live
),
dupes AS (
    SELECT count(*) - count(DISTINCT email_key) AS dup_by_email FROM norm
),
dupes_name AS (
    SELECT coalesce(sum(n - 1), 0) AS dup_by_name
    FROM (SELECT name_key, count(*) n FROM norm WHERE name_key NOT LIKE '%|?' GROUP BY 1) t
    WHERE n > 1
),
m AS (
    SELECT
        count(*)                                                                    AS live_contacts,
        avg(CASE WHEN persona IS NOT NULL AND persona <> '' THEN 1 ELSE 0 END)      AS persona_mapped,
        avg(CASE WHEN account_id IS NOT NULL THEN 1 ELSE 0 END)                    AS has_account,
        avg(CASE WHEN email = lower(trim(email))
                  AND regexp_matches(email, '^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$') THEN 1 ELSE 0 END) AS email_clean,
        avg(CASE WHEN phone IS NULL OR regexp_matches(phone, '^\+[1-9][0-9]{6,14}$') THEN 1 ELSE 0 END) AS phone_e164,
        avg(CASE WHEN state IS NULL OR length(state) = 2 THEN 1 ELSE 0 END)        AS state_clean
    FROM live
)
SELECT
    m.live_contacts,
    (SELECT greatest(dup_by_email, dup_by_name) FROM dupes, dupes_name)              AS duplicate_contacts,
    round((SELECT greatest(dup_by_email, dup_by_name) FROM dupes, dupes_name) / m.live_contacts, 4) AS duplicate_rate,
    round(m.persona_mapped, 4) AS persona_mapped,
    round(m.has_account, 4)    AS has_account,
    round(m.email_clean, 4)    AS email_clean,
    round(m.phone_e164, 4)     AS phone_e164,
    round(m.state_clean, 4)    AS state_clean,
    round(100 * (
          0.30 * (1 - least(1.0, (SELECT greatest(dup_by_email, dup_by_name) FROM dupes, dupes_name) / m.live_contacts * 5))
        + 0.25 * m.persona_mapped
        + 0.20 * m.has_account
        + 0.10 * m.email_clean
        + 0.10 * m.phone_e164
        + 0.05 * m.state_clean
    ), 1) AS health_score
FROM m;
