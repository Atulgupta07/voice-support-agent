-- Amazon India Customer Support Voice Agent Schema

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS customers (
    customer_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    phone_number VARCHAR(32) UNIQUE NOT NULL,
    full_name VARCHAR(255),
    preferred_language VARCHAR(32) NOT NULL DEFAULT 'English',
    total_calls INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS call_logs (
    call_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    customer_id UUID NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
    phone_number VARCHAR(32) NOT NULL,
    order_id VARCHAR(64),
    purpose VARCHAR(32) NOT NULL CHECK (purpose IN ('Inquiry', 'Complaint', 'Appointment')),
    sub_category VARCHAR(128),
    issue_summary TEXT,
    needs_human BOOLEAN NOT NULL DEFAULT FALSE,
    call_status VARCHAR(64) NOT NULL DEFAULT 'Completed',
    call_duration_sec INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS human_callbacks (
    callback_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    call_id UUID NOT NULL REFERENCES call_logs(call_id) ON DELETE CASCADE,
    customer_id UUID NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
    caller_name VARCHAR(255),
    phone_number VARCHAR(32) NOT NULL,
    order_id VARCHAR(64),
    requested_slot VARCHAR(128),
    escalation_reason TEXT,
    agent_status VARCHAR(64) NOT NULL DEFAULT 'Pending',
    assigned_agent VARCHAR(255) NOT NULL DEFAULT 'Unassigned',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_call_logs_customer_id ON call_logs(customer_id);
CREATE INDEX IF NOT EXISTS idx_call_logs_purpose ON call_logs(purpose);
CREATE INDEX IF NOT EXISTS idx_call_logs_created_at ON call_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_human_callbacks_status ON human_callbacks(agent_status);
CREATE INDEX IF NOT EXISTS idx_human_callbacks_created_at ON human_callbacks(created_at DESC);
