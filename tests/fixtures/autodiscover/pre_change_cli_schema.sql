-- Registry schema BEFORE cli_proposal existed: init_db() of commit 3cef2db^
-- (the parent of the commit that added CliProposal), dumped from sqlite_master.
-- US-CLIREG-AUTODISCOVER-06 AC-02 builds its "pre-change registry DB" from this.
CREATE TABLE capability (
	id INTEGER NOT NULL,
	cli_slug VARCHAR NOT NULL,
	intent_tags VARCHAR NOT NULL,
	input_types VARCHAR NOT NULL,
	output_types VARCHAR NOT NULL,
	side_effect VARCHAR NOT NULL,
	confidence VARCHAR NOT NULL,
	provenance VARCHAR,
	PRIMARY KEY (id),
	FOREIGN KEY(cli_slug) REFERENCES cli (slug)
);
CREATE TABLE cli (
	slug VARCHAR NOT NULL,
	lang VARCHAR NOT NULL,
	bucket VARCHAR,
	project VARCHAR,
	path VARCHAR,
	launch_spec VARCHAR NOT NULL,
	description VARCHAR NOT NULL,
	description_provenance VARCHAR,
	source_class VARCHAR,
	health_cmd VARCHAR,
	health_status VARCHAR NOT NULL,
	health_checked_at FLOAT,
	work_status VARCHAR DEFAULT 'unknown' NOT NULL,
	work_checked_at FLOAT,
	not_standalone BOOLEAN NOT NULL,
	fixed_by VARCHAR,
	enabled BOOLEAN NOT NULL,
	a2a_invokable BOOLEAN NOT NULL,
	source_run_id VARCHAR,
	last_seen_at FLOAT,
	updated_at FLOAT,
	PRIMARY KEY (slug)
);
CREATE TABLE cliedge (
	id INTEGER NOT NULL,
	from_slug VARCHAR NOT NULL,
	to_slug VARCHAR NOT NULL,
	via_type VARCHAR NOT NULL,
	recomputed_at FLOAT NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(from_slug) REFERENCES cli (slug),
	FOREIGN KEY(to_slug) REFERENCES cli (slug)
);
CREATE TABLE delivery (
	id INTEGER NOT NULL,
	subscriber_id INTEGER NOT NULL,
	event_id VARCHAR NOT NULL,
	event_type VARCHAR NOT NULL,
	payload VARCHAR NOT NULL,
	attempts INTEGER NOT NULL,
	delivered BOOLEAN NOT NULL,
	dead_lettered BOOLEAN NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(subscriber_id) REFERENCES subscriber (id)
);
CREATE TABLE subscriber (
	id INTEGER NOT NULL,
	url VARCHAR NOT NULL,
	hmac_secret VARCHAR NOT NULL,
	seq INTEGER NOT NULL,
	enabled BOOLEAN NOT NULL,
	PRIMARY KEY (id)
);
