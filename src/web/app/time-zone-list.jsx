const commonZones = ["UTC", "Australia/Sydney", "America/New_York"]

export const TIME_ZONE_LIST = "workspace-time-zones"

// One suggestion list for every time-zone field in the workspace. Render it once and point
// each field at it with `list={TIME_ZONE_LIST}`.
export default function TimeZoneList({ zone }) {
  const zones = commonZones.includes(zone) ? commonZones : [zone, ...commonZones]
  return (
    <datalist id={TIME_ZONE_LIST}>
      {zones.map((value) => <option key={value} value={value} />)}
    </datalist>
  )
}
