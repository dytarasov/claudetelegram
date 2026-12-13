-- Обида и блок у Сасси — рядом с карточкой и отношением к человеку.
-- sulk_until — до какого момента обижен (NULL — не обижен), sulk_reason — за что;
-- blocked_until — до какого момента человек в блоке (NULL — не в блоке).
ALTER TABLE sassy_people ADD COLUMN IF NOT EXISTS sulk_until    TIMESTAMPTZ;
ALTER TABLE sassy_people ADD COLUMN IF NOT EXISTS sulk_reason   TEXT;
ALTER TABLE sassy_people ADD COLUMN IF NOT EXISTS blocked_until TIMESTAMPTZ;
ALTER TABLE sassy_people ADD COLUMN IF NOT EXISTS block_reason  TEXT;
