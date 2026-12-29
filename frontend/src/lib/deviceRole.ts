import { useQuery } from "@tanstack/react-query";

import { fetchDeviceStatus } from "@/api/lan";

export function useDeviceRole(): "host" | "device" | undefined {
  const query = useQuery({
    queryKey: ["device-status"],
    queryFn: fetchDeviceStatus,
    staleTime: Infinity,
  });
  if (!query.data) return undefined;
  return query.data.state === "host" ? "host" : "device";
}
