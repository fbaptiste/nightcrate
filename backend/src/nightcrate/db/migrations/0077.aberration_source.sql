-- depends: 0076.legacy_date_obs_source

-- Existing measurements have unknown provenance until the image is readable.
ALTER TABLE aberration_analysis ADD COLUMN source_size INTEGER;
ALTER TABLE aberration_analysis ADD COLUMN source_mtime_ns INTEGER;
