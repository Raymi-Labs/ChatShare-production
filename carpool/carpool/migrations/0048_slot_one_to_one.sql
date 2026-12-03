ALTER TABLE public_slots ADD COLUMN memory_mb INTEGER NOT NULL DEFAULT 500;
ALTER TABLE public_slots ADD COLUMN chrome_state TEXT NOT NULL DEFAULT 'idle'
    CHECK (chrome_state IN ('idle', 'warming', 'active', 'cooling'));
