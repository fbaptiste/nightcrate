export function suggestedDeviceName(ua: string, maxTouchPoints: number): string {
  if (/Macintosh/i.test(ua) && maxTouchPoints > 1) return "iPad";
  if (/iPad/i.test(ua)) return "iPad";
  if (/iPhone/i.test(ua)) return "iPhone";
  if (/Android/i.test(ua)) {
    return /Mobile/i.test(ua) ? "Android phone" : "Android tablet";
  }
  // Large Android tablets request desktop sites, so they report "X11; Linux" without "Android".
  if (/Linux/i.test(ua)) return maxTouchPoints > 0 ? "Android tablet" : "Linux PC";
  if (/Macintosh|Mac OS X/i.test(ua)) return "Mac";
  if (/Windows/i.test(ua)) return "Windows PC";
  return "Device";
}
