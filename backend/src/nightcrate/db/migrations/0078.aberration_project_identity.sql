-- depends: 0077.aberration_source

-- Older project rows remain available offline until the image can be measured again.
ALTER TABLE aberration_analysis ADD COLUMN project_identity TEXT;
