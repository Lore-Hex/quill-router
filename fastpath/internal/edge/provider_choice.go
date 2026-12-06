package edge

import (
	"encoding/json"
	"slices"
	"strings"
)

func choiceWord(v any) string {
	if s, ok := v.(string); ok && len(s) <= 64 {
		return strings.ToLower(strings.TrimSpace(s))
	}
	return ""
}

func choiceEnum(v any, allowed ...string) string {
	if s := choiceWord(v); slices.Contains(allowed, s) {
		return s
	}
	return "unrecorded"
}

func choiceList(v any, known func(string) bool) any {
	var items []any
	switch value := v.(type) {
	case []any:
		items = value
	case string:
		if len(value) > 2048 {
			return "unrecorded"
		}
		for _, item := range strings.Split(value, ",") {
			if strings.TrimSpace(item) != "" {
				items = append(items, item)
			}
		}
	default:
		return "unrecorded"
	}
	if len(items) > 32 {
		return "unrecorded"
	}
	slugs := make([]string, 0, len(items))
	for _, item := range items {
		s := strings.ReplaceAll(strings.ReplaceAll(choiceWord(item), "_", "-"), " ", "-")
		if !known(s) {
			return "unrecorded"
		}
		slugs = append(slugs, s)
	}
	return slugs
}

func providerChoice(raw, top json.RawMessage, known func(string) bool) map[string]any {
	p := map[string]any{}
	switch string(top) {
	case "true":
		p["top_level_allow_fallbacks"] = true
	case "false":
		p["top_level_allow_fallbacks"] = false
	}
	if len(raw) == 0 {
		return p
	}
	var f map[string]any
	if len(raw) > 8192 || json.Unmarshal(raw, &f) != nil {
		p["projection_unavailable"] = true
		return p
	}
	for _, k := range []string{"only", "order", "ignore"} {
		if f[k] != nil {
			p[k] = choiceList(f[k], known)
		}
	}
	for _, k := range []string{"allow_fallbacks", "zdr", "require_parameters"} {
		if b, ok := f[k].(bool); ok {
			p[k] = b
		}
	}
	for _, k := range []string{"billing", "usage", "usage_type"} {
		if f[k] != nil {
			p[k] = choiceEnum(f[k], "credits", "credit", "prepaid", "byok", "bring-your-own-key")
		}
	}
	if f["data_collection"] != nil {
		p["data_collection"] = choiceEnum(f["data_collection"], "allow", "deny")
	}
	if f["min_privacy"] != nil {
		p["min_privacy"] = choiceEnum(f["min_privacy"], "standard", "any", "no_store", "no-store", "nostore",
			"zdr", "zero_retention", "zero-retention", "verified", "confidential", "trusted", "e2e", "e2ee", "max", "maximum")
	}
	if v, ok := f["sort"].(map[string]any); ok {
		sort := map[string]string{}
		for _, k := range []string{"by", "sort", "strategy"} {
			if value, exists := v[k]; exists {
				sort[k] = choiceEnum(value, "price", "latency", "throughput")
			}
		}
		if value, exists := v["partition"]; exists {
			sort["partition"] = choiceEnum(value, "model", "none")
		}
		p["sort"] = sort
	} else if f["sort"] != nil {
		p["sort"] = choiceEnum(f["sort"], "price", "latency", "throughput")
	}
	var other []string
	for _, k := range []string{"country", "headquarters_country", "jurisdiction", "max_price", "preferred_max_latency", "preferred_min_throughput", "provider_country"} {
		if f[k] != nil {
			other = append(other, k)
		}
	}
	if len(other) > 0 {
		p["other_filters_present"] = other
	}
	return p
}

func (e *Edge) recordProviderChoice(d *Decision, generationID string) {
	if len(d.Input.Candidates) == 0 || d.Snapshot == nil {
		return
	}
	eligible := make(map[string]struct{}, len(d.Input.Candidates))
	for _, candidate := range d.Input.Candidates {
		eligible[candidate.Provider] = struct{}{}
	}
	params := providerChoice(d.Routing.Provider, d.Routing.AllowFallbacks, d.Snapshot.KnownProviderFilter)
	if models := d.Routing.Models; models != nil {
		params["models"] = "unrecorded"
		if len(models) <= 32 && !slices.ContainsFunc(models, func(m string) bool {
			return len(m) > 192 || !d.Snapshot.KnownCatalogModel(m)
		}) {
			params["models"] = models
		}
	}
	event := map[string]any{"v": 1, "source": "go", "generation_id": generationID,
		"primary": d.Input.Candidates[0].Provider, "eligible_providers": len(eligible),
		"params": params}
	if line, err := json.Marshal(event); err == nil {
		e.cfg.Logf("gateway.provider_choice %s", line)
	}
}
