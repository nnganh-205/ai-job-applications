-- Tệp khởi tạo cấu trúc PostgreSQL của dự án KLTN.
-- Gồm hai schema, 16 bảng, các ràng buộc và chỉ mục.
-- Chạy một lần trên database trống trước khi khởi động backend.
-- Tệp chứa định nghĩa bảng và chỉ mục. Dữ liệu của các bảng được lưu riêng.

CREATE SCHEMA kltn_app;
CREATE SCHEMA kltn_checkpoints;

-- Hồ sơ nghề nghiệp và CV

-- Lưu nội dung hồ sơ, CV và các bản ghi nghiệp vụ theo loại và ID.
CREATE TABLE kltn_app.records (
    kind text NOT NULL,
    record_id text NOT NULL,
    payload jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT records_pkey PRIMARY KEY (kind, record_id)
);

-- Trỏ từ hồ sơ gốc tới phiên bản hiện tại.
CREATE TABLE kltn_app.profile_heads (
    root_id text NOT NULL,
    revision_id text NOT NULL,
    CONSTRAINT profile_heads_pkey PRIMARY KEY (root_id)
);

-- Lưu quan hệ giữa các phiên bản hồ sơ.
CREATE TABLE kltn_app.profile_revisions (
    revision_id text NOT NULL,
    root_id text NOT NULL,
    parent_id text,
    session_id text,
    changed_paths jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT profile_revisions_pkey PRIMARY KEY (revision_id)
);
CREATE INDEX profile_revision_root ON kltn_app.profile_revisions
    USING btree (root_id, created_at);

-- Tin tuyển dụng

-- Lưu tin hiện tại cùng các trường dùng để lọc và tìm kiếm.
CREATE TABLE kltn_app.job_postings (
    posting_id text NOT NULL,
    source_name text NOT NULL,
    external_id text NOT NULL,
    title text NOT NULL,
    company text,
    location text,
    employment_type text,
    workplace_type text,
    saved boolean DEFAULT false NOT NULL,
    content_hash text NOT NULL,
    payload jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT job_postings_pkey PRIMARY KEY (posting_id),
    CONSTRAINT job_postings_source_name_external_id_key UNIQUE (source_name, external_id)
);
CREATE INDEX jobs_experience ON kltn_app.job_postings
    USING btree (((payload ->> 'experience_level'::text)));
CREATE INDEX jobs_industry ON kltn_app.job_postings
    USING btree (((payload ->> 'industry'::text)));
CREATE INDEX jobs_location ON kltn_app.job_postings
    USING btree (location);
CREATE INDEX jobs_salary ON kltn_app.job_postings
    USING btree (
        ((payload ->> 'salary_currency'::text)),
        ((payload ->> 'salary_period'::text)),
        (((payload ->> 'salary_min'::text))::numeric)
    )
    WHERE ((payload ->> 'salary_min'::text) IS NOT NULL);
CREATE INDEX jobs_saved ON kltn_app.job_postings
    USING btree (saved) WHERE saved;
CREATE INDEX jobs_search ON kltn_app.job_postings
    USING gin (to_tsvector(
        'simple'::regconfig,
        ((((title || ' '::text) || COALESCE(company, ''::text)) || ' '::text)
            || COALESCE((payload ->> 'description'::text), ''::text))
    ));
CREATE INDEX jobs_source ON kltn_app.job_postings
    USING btree (source_name);

-- Lưu nội dung tin theo mã băm tại từng thời điểm.
CREATE TABLE kltn_app.job_snapshots (
    posting_id text NOT NULL,
    content_hash text NOT NULL,
    payload jsonb NOT NULL,
    captured_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT job_snapshots_pkey PRIMARY KEY (posting_id, content_hash),
    CONSTRAINT job_snapshots_posting_id_fkey FOREIGN KEY (posting_id) REFERENCES kltn_app.job_postings(posting_id)
);

-- Tài khoản

-- Lưu tài khoản, quyền truy cập và mã băm mật khẩu.
CREATE TABLE kltn_app.auth_users (
    user_id text NOT NULL,
    email text NOT NULL,
    full_name text NOT NULL,
    password_hash text NOT NULL,
    created_at double precision NOT NULL,
    role text DEFAULT 'user'::text NOT NULL,
    is_active integer DEFAULT 1 NOT NULL,
    CONSTRAINT auth_users_is_active_check CHECK ((is_active = ANY (ARRAY[0, 1]))),
    CONSTRAINT auth_users_role_check CHECK ((role = ANY (ARRAY['user'::text, 'admin'::text]))),
    CONSTRAINT auth_users_email_key UNIQUE (email),
    CONSTRAINT auth_users_pkey PRIMARY KEY (user_id)
);

-- Lưu phiên đăng nhập gắn với tài khoản.
CREATE TABLE kltn_app.auth_sessions (
    token_hash text NOT NULL,
    user_id text NOT NULL,
    csrf_token text NOT NULL,
    expires_at double precision NOT NULL,
    CONSTRAINT auth_sessions_pkey PRIMARY KEY (token_hash),
    CONSTRAINT auth_sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES kltn_app.auth_users(user_id) ON DELETE CASCADE
);
CREATE INDEX auth_sessions_expiry ON kltn_app.auth_sessions
    USING btree (expires_at);

-- Hàng đợi AI và quản trị

-- Theo dõi yêu cầu xử lý nền, tiến độ và kết quả.
CREATE TABLE kltn_app.tasks (
    task_id text NOT NULL,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    idempotency_key text NOT NULL,
    status text DEFAULT 'queued'::text NOT NULL,
    attempt integer DEFAULT 0 NOT NULL,
    worker_token text,
    result jsonb,
    error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    progress jsonb,
    owner_id text DEFAULT 'local-demo'::text NOT NULL,
    CONSTRAINT tasks_kind_check CHECK ((kind = ANY (ARRAY['cv'::text, 'evaluate'::text, 'interview'::text, 'assistant'::text]))),
    CONSTRAINT tasks_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'running'::text, 'completed'::text, 'failed'::text]))),
    CONSTRAINT tasks_owner_idempotency UNIQUE (owner_id, idempotency_key),
    CONSTRAINT tasks_pkey PRIMARY KEY (task_id)
);
CREATE INDEX tasks_owner_recent ON kltn_app.tasks
    USING btree (owner_id, created_at DESC);
CREATE INDEX tasks_pending ON kltn_app.tasks
    USING btree (created_at, task_id) WHERE (status = 'queued'::text);

-- Lưu tài liệu và dữ liệu phục vụ truy xuất RAG.
CREATE TABLE kltn_app.admin_documents (
    document_id text NOT NULL,
    payload text NOT NULL,
    updated_at double precision NOT NULL,
    CONSTRAINT admin_documents_pkey PRIMARY KEY (document_id)
);

-- Lưu cấu hình danh mục mẫu CV.
CREATE TABLE kltn_app.admin_templates (
    template_id text NOT NULL,
    payload text NOT NULL,
    updated_at double precision NOT NULL,
    CONSTRAINT admin_templates_pkey PRIMARY KEY (template_id)
);

-- Lưu nhật ký thao tác quản trị.
CREATE TABLE kltn_app.admin_audit (
    audit_id text NOT NULL,
    actor_id text NOT NULL,
    action text NOT NULL,
    target_id text NOT NULL,
    detail text NOT NULL,
    created_at double precision NOT NULL,
    CONSTRAINT admin_audit_pkey PRIMARY KEY (audit_id)
);
CREATE INDEX admin_audit_recent ON kltn_app.admin_audit
    USING btree (created_at DESC);

-- Lịch sử migration của ứng dụng

-- Giữ cấu trúc bảng lịch sử tương ứng với database trước đây.
CREATE TABLE kltn_app.schema_migrations (
    name text NOT NULL,
    checksum text NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT schema_migrations_pkey PRIMARY KEY (name)
);

-- Trạng thái LangGraph

-- Theo dõi phiên bản migration của PostgresSaver.
CREATE TABLE kltn_checkpoints.checkpoint_migrations (
    v integer NOT NULL,
    CONSTRAINT checkpoint_migrations_pkey PRIMARY KEY (v)
);

-- Lưu trạng thái, metadata và checkpoint cha của từng luồng.
CREATE TABLE kltn_checkpoints.checkpoints (
    thread_id text NOT NULL,
    checkpoint_ns text DEFAULT ''::text NOT NULL,
    checkpoint_id text NOT NULL,
    parent_checkpoint_id text,
    type text,
    checkpoint jsonb NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT checkpoints_pkey PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE INDEX checkpoints_thread_id_idx ON kltn_checkpoints.checkpoints
    USING btree (thread_id);

-- Lưu dữ liệu nhị phân theo kênh và phiên bản trong luồng.
CREATE TABLE kltn_checkpoints.checkpoint_blobs (
    thread_id text NOT NULL,
    checkpoint_ns text DEFAULT ''::text NOT NULL,
    channel text NOT NULL,
    version text NOT NULL,
    type text NOT NULL,
    blob bytea,
    CONSTRAINT checkpoint_blobs_pkey PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);
CREATE INDEX checkpoint_blobs_thread_id_idx ON kltn_checkpoints.checkpoint_blobs
    USING btree (thread_id);

-- Lưu các giá trị được ghi trong lúc xử lý từng checkpoint.
CREATE TABLE kltn_checkpoints.checkpoint_writes (
    thread_id text NOT NULL,
    checkpoint_ns text DEFAULT ''::text NOT NULL,
    checkpoint_id text NOT NULL,
    task_id text NOT NULL,
    idx integer NOT NULL,
    channel text NOT NULL,
    type text,
    blob bytea NOT NULL,
    task_path text DEFAULT ''::text NOT NULL,
    CONSTRAINT checkpoint_writes_pkey PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
CREATE INDEX checkpoint_writes_thread_id_idx ON kltn_checkpoints.checkpoint_writes
    USING btree (thread_id);
