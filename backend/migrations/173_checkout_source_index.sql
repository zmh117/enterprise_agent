-- postgres-only
ALTER TABLE knowledge.code_checkout ADD COLUMN source_index_sha256 TEXT
    CHECK (source_index_sha256 IS NULL OR source_index_sha256 ~ '^[0-9a-f]{64}$');
-- postgres-only
COMMENT ON COLUMN knowledge.code_checkout.source_index_sha256 IS '当前检出代次已核准的只读全文及符号索引摘要，空值使用原扫描';
-- sqlite-only
ALTER TABLE "knowledge.code_checkout" ADD COLUMN source_index_sha256 TEXT
    CHECK (source_index_sha256 IS NULL OR (length(source_index_sha256)=64 AND source_index_sha256 NOT GLOB '*[^0-9a-f]*'));
