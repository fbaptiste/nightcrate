import type { UpdatesStatus } from "@/api/updates";

// Refresh local status while visible. The backend decides when GitHub is due.
export function updateStatusInterval(
  query: { state: { data: UpdatesStatus | undefined } },
): number | false {
  return query.state.data?.check_automatically ? 60_000 : false;
}
