# The upstream dashboard uses a datasource placeholder resolved by manual import.
if .uid != "yggflare-monitoring" or (.panels | type) != "array" or (.panels | length) == 0 then
  error("Unexpected Yggflare dashboard UID or panels")
elif ([.. | objects | select(.type == "prometheus" and .uid == "${DS_PROMETHEUS}")] | length) == 0 then
  error("Missing Yggflare Prometheus import placeholder")
else
  del(.id, .__inputs, .__requires)
  | .editable = false
  | walk(if type == "object" and .type == "prometheus" and .uid == "${DS_PROMETHEUS}"
         then .uid = $prometheus_uid else . end)
  | if any(.. | strings; contains("${DS_PROMETHEUS}"))
    then error("Unresolved Prometheus import placeholder") else . end
end
