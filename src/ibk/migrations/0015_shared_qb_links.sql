-- Several IBK records may point at the same QuickBooks record, so the
-- one-link-per-QB-name index goes away. The entity index remains, so each
-- IBK record still links to at most one QuickBooks record per role.
DROP INDEX qb_links_qb_name_unique;
