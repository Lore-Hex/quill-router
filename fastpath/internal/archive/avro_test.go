package archive

import (
	"bytes"
	"compress/flate"
	"errors"
	"io"
	"math"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"time"
)

const testSchema = `{
  "type": "record",
  "name": "PubsubMessageWithMetadata",
  "namespace": "com.google.pubsub",
  "fields": [
    {"name": "subscription_name", "type": "string"},
    {"name": "message_id", "type": "string"},
    {"name": "publish_time", "type": {"type": "long", "logicalType": "timestamp-micros"}},
    {"name": "attributes", "type": {"type": "map", "values": "string"}},
    {"name": "data", "type": "bytes"}
  ]
}`

var testSync = [16]byte{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}

func appendLong(dst []byte, n int64) []byte {
	u := uint64((n << 1) ^ (n >> 63))
	for u >= 0x80 {
		dst = append(dst, byte(u&0x7f)|0x80)
		u >>= 7
	}
	return append(dst, byte(u))
}

func appendBytes(dst, b []byte) []byte {
	dst = appendLong(dst, int64(len(b)))
	return append(dst, b...)
}

func appendString(dst []byte, s string) []byte {
	dst = appendLong(dst, int64(len(s)))
	return append(dst, s...)
}

type mapEntry struct {
	key string
	val []byte
}

func appendMapPositive(dst []byte, entries []mapEntry) []byte {
	if len(entries) > 0 {
		dst = appendLong(dst, int64(len(entries)))
		for _, e := range entries {
			dst = appendString(dst, e.key)
			dst = appendBytes(dst, e.val)
		}
	}
	return appendLong(dst, 0)
}

func appendMapNegative(dst []byte, entries []mapEntry) []byte {
	if len(entries) > 0 {
		var body []byte
		for _, e := range entries {
			body = appendString(body, e.key)
			body = appendBytes(body, e.val)
		}
		dst = appendLong(dst, -int64(len(entries)))
		dst = appendLong(dst, int64(len(body)))
		dst = append(dst, body...)
	}
	return appendLong(dst, 0)
}

type encodeOpts struct {
	codec           string // "", "null", "deflate", or custom; omitCodec omits avro.codec
	omitCodec       bool
	schema          string
	omitSchema      bool
	extraMeta       []mapEntry
	negativeMeta    bool
	negativeAttrs   bool
	multiBlockAttrs bool
	flateLevel      int
	sync            [16]byte
}

func defaultEncodeOpts() encodeOpts {
	return encodeOpts{
		codec:      "null",
		schema:     testSchema,
		flateLevel: flate.DefaultCompression,
		sync:       testSync,
	}
}

func encodeMessage(m Message, negativeAttrs, multiBlockAttrs bool) []byte {
	var b []byte
	b = appendString(b, m.SubscriptionName)
	b = appendString(b, m.MessageID)
	b = appendLong(b, m.PublishTime.UnixMicro())

	var entries []mapEntry
	for k, v := range m.Attributes {
		entries = append(entries, mapEntry{key: k, val: []byte(v)})
	}
	switch {
	case multiBlockAttrs && len(entries) >= 2:
		b = appendMapPositiveBlock(b, entries[:1])
		b = appendMapNegativeBlock(b, entries[1:])
		b = appendLong(b, 0)
	case negativeAttrs:
		b = appendMapNegative(b, entries)
	default:
		b = appendMapPositive(b, entries)
	}
	b = appendBytes(b, m.Data)
	return b
}

func appendMapPositiveBlock(dst []byte, entries []mapEntry) []byte {
	dst = appendLong(dst, int64(len(entries)))
	for _, e := range entries {
		dst = appendString(dst, e.key)
		dst = appendBytes(dst, e.val)
	}
	return dst
}

func appendMapNegativeBlock(dst []byte, entries []mapEntry) []byte {
	var body []byte
	for _, e := range entries {
		body = appendString(body, e.key)
		body = appendBytes(body, e.val)
	}
	dst = appendLong(dst, -int64(len(entries)))
	dst = appendLong(dst, int64(len(body)))
	return append(dst, body...)
}

func encodeHeader(t *testing.T, opts encodeOpts) []byte {
	t.Helper()
	var out []byte
	out = append(out, avroMagic[:]...)
	var meta []mapEntry
	if !opts.omitSchema {
		meta = append(meta, mapEntry{key: "avro.schema", val: []byte(opts.schema)})
	}
	if !opts.omitCodec {
		meta = append(meta, mapEntry{key: "avro.codec", val: []byte(opts.codec)})
	}
	meta = append(meta, opts.extraMeta...)
	if opts.negativeMeta {
		out = appendMapNegative(out, meta)
	} else {
		out = appendMapPositive(out, meta)
	}
	out = append(out, opts.sync[:]...)
	return out
}

func compressFlate(t *testing.T, raw []byte, level int) []byte {
	t.Helper()
	var buf bytes.Buffer
	w, err := flate.NewWriter(&buf, level)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := w.Write(raw); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func encodeFile(t *testing.T, opts encodeOpts, blocks [][]Message) []byte {
	t.Helper()
	out := encodeHeader(t, opts)
	for _, blk := range blocks {
		var body []byte
		for _, m := range blk {
			body = append(body, encodeMessage(m, opts.negativeAttrs, opts.multiBlockAttrs)...)
		}
		if opts.codec == "deflate" {
			body = compressFlate(t, body, opts.flateLevel)
		}
		out = appendLong(out, int64(len(blk)))
		out = appendLong(out, int64(len(body)))
		out = append(out, body...)
		out = append(out, opts.sync[:]...)
	}
	return out
}

func sampleMessages() []Message {
	return []Message{
		{
			SubscriptionName: "projects/p/subscriptions/settle-log-archive",
			MessageID:        "1001",
			PublishTime:      time.Date(2026, 12, 24, 22, 1, 2, 123456000, time.UTC),
			Attributes:       map[string]string{"ordering_key": "lease-a", "extra": "one"},
			Data:             []byte{0x00, 0x01, 0xff, 'a', 'b'},
		},
		{
			SubscriptionName: "projects/p/subscriptions/settle-log-archive",
			MessageID:        "1002",
			PublishTime:      time.Date(1969, 12, 31, 23, 59, 59, 0, time.UTC),
			Attributes:       map[string]string{},
			Data:             []byte{},
		},
		{
			SubscriptionName: "projects/p/subscriptions/settle-log-archive",
			MessageID:        "1003",
			PublishTime:      time.Date(2026, 12, 24, 22, 1, 5, 0, time.UTC),
			Attributes:       map[string]string{"ordering_key": "lease-b", "k1": "v1", "k2": "v2"},
			Data:             []byte(`{"v":1,"kind":"tick"}`),
		},
	}
}

func TestDecodeValidFiles(t *testing.T) {
	msgs := sampleMessages()
	cases := []struct {
		name   string
		opts   func() encodeOpts
		blocks [][]Message
		want   []Message
	}{
		{
			name:   "null codec single block",
			opts:   defaultEncodeOpts,
			blocks: [][]Message{msgs},
			want:   msgs,
		},
		{
			name: "absent codec defaults to null",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.omitCodec = true
				return o
			},
			blocks: [][]Message{msgs[:1], msgs[1:]},
			want:   msgs,
		},
		{
			name: "deflate default compression multiple blocks",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.codec = "deflate"
				return o
			},
			blocks: [][]Message{msgs[:2], msgs[2:]},
			want:   msgs,
		},
		{
			name: "deflate no compression",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.codec = "deflate"
				o.flateLevel = flate.NoCompression
				return o
			},
			blocks: [][]Message{msgs},
			want:   msgs,
		},
		{
			name: "deflate best compression",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.codec = "deflate"
				o.flateLevel = flate.BestCompression
				return o
			},
			blocks: [][]Message{msgs},
			want:   msgs,
		},
		{
			name:   "empty file with header only",
			opts:   defaultEncodeOpts,
			blocks: nil,
			want:   nil,
		},
		{
			name: "zero-message block followed by real block",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.codec = "deflate"
				return o
			},
			blocks: [][]Message{{}, msgs[:1], {}},
			want:   msgs[:1],
		},
		{
			name: "negative map form in metadata and attributes",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.negativeMeta = true
				o.negativeAttrs = true
				o.extraMeta = []mapEntry{{key: "custom.note", val: []byte("ok")}}
				return o
			},
			blocks: [][]Message{msgs},
			want:   msgs,
		},
		{
			name: "mixed positive and negative map blocks in attributes",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.multiBlockAttrs = true
				return o
			},
			blocks: [][]Message{msgs},
			want:   msgs,
		},
		{
			name: "schema with another namespace, doc strings, qualified name, and object primitive types",
			opts: func() encodeOpts {
				o := defaultEncodeOpts()
				o.schema = `{
					"type": "record",
					"name": "other.ns.PubsubMessageWithMetadata",
					"namespace": "ignored.ns",
					"doc": "Record doc.",
					"fields": [
						{"name": "subscription_name", "doc": "Sub.", "type": {"type": "string"}},
						{"name": "message_id", "type": "string"},
						{"name": "publish_time", "doc": "Time.", "type": {"type": "long", "logicalType": "timestamp-micros"}},
						{"name": "attributes", "type": {"type": "map", "values": {"type": "string"}}},
						{"name": "data", "type": {"type": "bytes"}}
					]
				}`
				return o
			},
			blocks: [][]Message{msgs[:1]},
			want:   msgs[:1],
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw := encodeFile(t, tc.opts(), tc.blocks)

			gotAll, err := DecodeAll(bytes.NewReader(raw))
			if err != nil {
				t.Fatalf("DecodeAll: %v", err)
			}
			if !reflect.DeepEqual(gotAll, tc.want) {
				t.Fatalf("DecodeAll:\ngot  %+v\nwant %+v", gotAll, tc.want)
			}

			dec, err := NewDecoder(bytes.NewReader(raw))
			if err != nil {
				t.Fatalf("NewDecoder: %v", err)
			}
			var streamed []Message
			for {
				m, err := dec.Next()
				if errors.Is(err, io.EOF) {
					break
				}
				if err != nil {
					t.Fatalf("Next: %v", err)
				}
				streamed = append(streamed, m)
			}
			if !reflect.DeepEqual(streamed, tc.want) {
				t.Fatalf("Next:\ngot  %+v\nwant %+v", streamed, tc.want)
			}
			// Calling Next again after EOF continues to return io.EOF.
			if _, err := dec.Next(); !errors.Is(err, io.EOF) {
				t.Fatalf("Next after EOF: got %v, want io.EOF", err)
			}
		})
	}
}

// brokenAfter gives data, and then err in place of the end.
type brokenAfter struct {
	data io.Reader
	err  error
}

func (b brokenAfter) Read(p []byte) (int, error) {
	n, err := b.data.Read(p)
	if err == io.EOF { //nolint:errorlint // bytes.Reader's own
		return n, b.err
	}
	return n, err
}

// A reader that fails between two blocks has not reached the file's end, also
// when its error wraps io.EOF.
func TestDecodeReaderFailsBetweenBlocks(t *testing.T) {
	broken := errors.New("stream broken")
	raw := encodeFile(t, defaultEncodeOpts(), [][]Message{sampleMessages()[:1]})
	got, err := DecodeAll(brokenAfter{bytes.NewReader(raw), errors.Join(io.EOF, broken)})
	if !errors.Is(err, broken) {
		t.Fatalf("DecodeAll: %d messages and %v, want the reader's error", len(got), err)
	}
}

func TestDecodeRefusals(t *testing.T) {
	oneMsg := sampleMessages()[:1]
	oneMsgBody := encodeMessage(oneMsg[0], false, false)

	withBadBlock := func(t *testing.T, opts encodeOpts, count, size int64, body []byte, sync [16]byte) []byte {
		t.Helper()
		out := encodeHeader(t, opts)
		out = appendLong(out, count)
		out = appendLong(out, size)
		out = append(out, body...)
		out = append(out, sync[:]...)
		return out
	}

	cases := []struct {
		name    string
		build   func(t *testing.T) []byte
		wantSub string
	}{
		{
			name: "bad magic",
			build: func(t *testing.T) []byte {
				b := encodeFile(t, defaultEncodeOpts(), nil)
				b[3] = 2
				return b
			},
			wantSub: "magic",
		},
		{
			name: "truncated magic",
			build: func(t *testing.T) []byte {
				return []byte{'O', 'b', 'j'}
			},
			wantSub: "magic",
		},
		{
			name: "unsupported codec snappy",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.codec = "snappy"
				return encodeFile(t, o, nil)
			},
			wantSub: "snappy",
		},
		{
			name: "empty codec string refused",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.codec = ""
				return encodeFile(t, o, nil)
			},
			wantSub: "avro.codec",
		},
		{
			name: "missing avro.schema",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.omitSchema = true
				return encodeFile(t, o, nil)
			},
			wantSub: "avro.schema",
		},
		{
			name: "invalid schema JSON",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = `{not json`
				return encodeFile(t, o, nil)
			},
			wantSub: "avro.schema",
		},
		{
			name: "trailing JSON after schema",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = testSchema + ` {}`
				return encodeFile(t, o, nil)
			},
			wantSub: "trailing",
		},
		{
			name: "wrong schema record type",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"record"`, `"enum"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "enum",
		},
		{
			name: "wrong schema record name",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"PubsubMessageWithMetadata"`, `"PubsubMessage"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "PubsubMessage",
		},
		{
			name: "schema record name with leading dot",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"PubsubMessageWithMetadata"`, `".PubsubMessageWithMetadata"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "PubsubMessageWithMetadata",
		},
		{
			name: "schema missing field",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = `{
					"type": "record",
					"name": "PubsubMessageWithMetadata",
					"fields": [
						{"name": "subscription_name", "type": "string"},
						{"name": "message_id", "type": "string"},
						{"name": "publish_time", "type": {"type": "long", "logicalType": "timestamp-micros"}},
						{"name": "attributes", "type": {"type": "map", "values": "string"}}
					]
				}`
				return encodeFile(t, o, nil)
			},
			wantSub: "4 fields",
		},
		{
			name: "schema extra field",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = `{
					"type": "record",
					"name": "PubsubMessageWithMetadata",
					"fields": [
						{"name": "subscription_name", "type": "string"},
						{"name": "message_id", "type": "string"},
						{"name": "publish_time", "type": {"type": "long", "logicalType": "timestamp-micros"}},
						{"name": "attributes", "type": {"type": "map", "values": "string"}},
						{"name": "data", "type": "bytes"},
						{"name": "extra", "type": "string"}
					]
				}`
				return encodeFile(t, o, nil)
			},
			wantSub: "6 fields",
		},
		{
			name: "schema wrong field order",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = `{
					"type": "record",
					"name": "PubsubMessageWithMetadata",
					"fields": [
						{"name": "message_id", "type": "string"},
						{"name": "subscription_name", "type": "string"},
						{"name": "publish_time", "type": {"type": "long", "logicalType": "timestamp-micros"}},
						{"name": "attributes", "type": {"type": "map", "values": "string"}},
						{"name": "data", "type": "bytes"}
					]
				}`
				return encodeFile(t, o, nil)
			},
			wantSub: "subscription_name",
		},
		{
			name: "schema publish_time missing logicalType",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `{"type": "long", "logicalType": "timestamp-micros"}`, `"long"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "publish_time",
		},
		{
			name: "schema publish_time wrong logicalType",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"timestamp-micros"`, `"timestamp-millis"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "timestamp-millis",
		},
		{
			name: "schema attributes map of bytes",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"values": "string"`, `"values": "bytes"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "attributes",
		},
		{
			name: "schema data union type refused",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"data", "type": "bytes"`, `"data", "type": ["null", "bytes"]`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "data",
		},
		{
			name: "schema subscription_name wrong type",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"subscription_name", "type": "string"`, `"subscription_name", "type": "bytes"`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "subscription_name",
		},
		{
			name: "schema message_id unexpected logicalType",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"message_id", "type": "string"`, `"message_id", "type": {"type": "string", "logicalType": "uuid"}`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "logicalType",
		},
		{
			name: "schema null namespace refused",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.schema = strings.Replace(testSchema, `"com.google.pubsub"`, `null`, 1)
				return encodeFile(t, o, nil)
			},
			wantSub: "namespace",
		},
		{
			name: "negative block count",
			build: func(t *testing.T) []byte {
				return withBadBlock(t, defaultEncodeOpts(), -1, int64(len(oneMsgBody)), oneMsgBody, testSync)
			},
			wantSub: "negative",
		},
		{
			name: "negative block size",
			build: func(t *testing.T) []byte {
				return withBadBlock(t, defaultEncodeOpts(), 1, -5, nil, testSync)
			},
			wantSub: "negative",
		},
		{
			name: "block size above max before decompression",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				out = appendLong(out, 1)
				out = appendLong(out, MaxBlockBytes+1)
				return out
			},
			wantSub: "exceeds maximum",
		},
		{
			name: "unread bytes left in block after last message",
			build: func(t *testing.T) []byte {
				body := append(append([]byte(nil), oneMsgBody...), 0x99)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "unread bytes",
		},
		{
			name: "unread bytes in zero-message block",
			build: func(t *testing.T) []byte {
				return withBadBlock(t, defaultEncodeOpts(), 0, 1, []byte{0x00}, testSync)
			},
			wantSub: "unread bytes",
		},
		{
			name: "wrong block sync marker",
			build: func(t *testing.T) []byte {
				badSync := testSync
				badSync[15] ^= 0xff
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(oneMsgBody)), oneMsgBody, badSync)
			},
			wantSub: "sync marker",
		},
		{
			name: "file ends mid-count varint",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				return append(out, 0x80)
			},
			wantSub: "EOF",
		},
		{
			name: "file ends after block count",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				return appendLong(out, 1)
			},
			wantSub: "EOF",
		},
		{
			name: "file ends inside block data",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				out = appendLong(out, 1)
				out = appendLong(out, int64(len(oneMsgBody)))
				return append(out, oneMsgBody[:len(oneMsgBody)-2]...)
			},
			wantSub: "EOF",
		},
		{
			name: "file ends before block sync marker",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				out = appendLong(out, 1)
				out = appendLong(out, int64(len(oneMsgBody)))
				return append(out, oneMsgBody...)
			},
			wantSub: "unexpected EOF",
		},
		{
			name: "file ends inside block sync marker",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				out = appendLong(out, 1)
				out = appendLong(out, int64(len(oneMsgBody)))
				out = append(out, oneMsgBody...)
				return append(out, testSync[:8]...)
			},
			wantSub: "EOF",
		},
		{
			name: "varint too long in block count (11 bytes)",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				return append(out, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x00)
			},
			wantSub: "varint",
		},
		{
			name: "varint overflows 64 bits on 10th byte",
			build: func(t *testing.T) []byte {
				out := encodeHeader(t, defaultEncodeOpts())
				return append(out, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x02)
			},
			wantSub: "varint",
		},
		{
			name: "varint too long inside message",
			build: func(t *testing.T) []byte {
				bad := []byte{0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x01}
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(bad)), bad, testSync)
			},
			wantSub: "varint",
		},
		{
			name: "corrupted deflate block",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.codec = "deflate"
				bad := []byte{0xff, 0xff, 0xff}
				return withBadBlock(t, o, 1, int64(len(bad)), bad, testSync)
			},
			wantSub: "deflate",
		},
		{
			name: "trailing bytes after deflate stream",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.codec = "deflate"
				comp := append(compressFlate(t, oneMsgBody, flate.DefaultCompression), 0x42)
				return withBadBlock(t, o, 1, int64(len(comp)), comp, testSync)
			},
			wantSub: "trailing bytes after deflate",
		},
		{
			name: "invalid UTF-8 in message string",
			build: func(t *testing.T) []byte {
				var body []byte
				body = appendBytes(body, []byte{0xff, 0xfe})
				body = appendString(body, "m1")
				body = appendLong(body, 0)
				body = appendLong(body, 0)
				body = appendBytes(body, nil)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "UTF-8",
		},
		{
			name: "negative string length inside message",
			build: func(t *testing.T) []byte {
				var body []byte
				body = appendLong(body, -1)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "negative",
		},
		{
			name: "negative map count math.MinInt64 in attributes",
			build: func(t *testing.T) []byte {
				var body []byte
				body = appendString(body, "sub")
				body = appendString(body, "m1")
				body = appendLong(body, 0)
				body = appendLong(body, math.MinInt64)
				body = appendLong(body, 0)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "overflows",
		},
		{
			name: "negative map block size in attributes",
			build: func(t *testing.T) []byte {
				var body []byte
				body = appendString(body, "sub")
				body = appendString(body, "m1")
				body = appendLong(body, 0)
				body = appendLong(body, -1)
				body = appendLong(body, -4)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "negative map block size",
		},
		{
			name: "trailing bytes inside negative-count attributes map block",
			build: func(t *testing.T) []byte {
				var entry []byte
				entry = appendString(entry, "k")
				entry = appendString(entry, "v")
				entry = append(entry, 0xaa) // extra byte counted in map block size
				var body []byte
				body = appendString(body, "sub")
				body = appendString(body, "m1")
				body = appendLong(body, 0)
				body = appendLong(body, -1)
				body = appendLong(body, int64(len(entry)))
				body = append(body, entry...)
				body = appendLong(body, 0)
				body = appendBytes(body, nil)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "unread bytes left in map block",
		},
		{
			name: "duplicate attribute key",
			build: func(t *testing.T) []byte {
				var body []byte
				body = appendString(body, "sub")
				body = appendString(body, "m1")
				body = appendLong(body, 0)
				body = appendMapPositive(body, []mapEntry{
					{key: "ordering_key", val: []byte("a")},
					{key: "ordering_key", val: []byte("b")},
				})
				body = appendBytes(body, nil)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "duplicate",
		},
		{
			name: "duplicate header metadata key",
			build: func(t *testing.T) []byte {
				o := defaultEncodeOpts()
				o.extraMeta = []mapEntry{{key: "avro.codec", val: []byte("null")}}
				return encodeFile(t, o, nil)
			},
			wantSub: "duplicate",
		},
		{
			name: "short block size in negative-count attributes map block",
			build: func(t *testing.T) []byte {
				var entry []byte
				entry = appendString(entry, "longkey")
				entry = appendString(entry, "longval")
				var body []byte
				body = appendString(body, "sub")
				body = appendString(body, "m1")
				body = appendLong(body, 0)
				body = appendLong(body, -1)
				body = appendLong(body, 3) // smaller than entry
				body = append(body, entry...)
				body = appendLong(body, 0)
				body = appendBytes(body, nil)
				return withBadBlock(t, defaultEncodeOpts(), 1, int64(len(body)), body, testSync)
			},
			wantSub: "EOF",
		},
		{
			name: "trailing bytes in negative-count header metadata block",
			build: func(t *testing.T) []byte {
				var out []byte
				out = append(out, avroMagic[:]...)
				var entry []byte
				entry = appendString(entry, "avro.schema")
				entry = appendBytes(entry, []byte(testSchema))
				entry = append(entry, 0x77) // extra byte inside header map block
				out = appendLong(out, -1)
				out = appendLong(out, int64(len(entry)))
				out = append(out, entry...)
				out = appendLong(out, 0)
				out = append(out, testSync[:]...)
				return out
			},
			wantSub: "unread bytes left in header metadata map block",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw := tc.build(t)
			_, err := DecodeAll(bytes.NewReader(raw))
			if err == nil {
				t.Fatalf("expected error containing %q, got nil", tc.wantSub)
			}
			if !strings.Contains(err.Error(), tc.wantSub) {
				t.Fatalf("error %q does not contain %q", err.Error(), tc.wantSub)
			}
		})
	}
}

func TestDecodeRefusesDecompressedBlockOverLimit(t *testing.T) {
	o := defaultEncodeOpts()
	o.codec = "deflate"
	bigMsg := Message{
		SubscriptionName: "sub",
		MessageID:        "m1",
		PublishTime:      time.Date(2026, 12, 24, 0, 0, 0, 0, time.UTC),
		Attributes:       map[string]string{"ordering_key": "lease-a"},
		Data:             bytes.Repeat([]byte{'x'}, 8192),
	}
	raw := encodeFile(t, o, [][]Message{{bigMsg}})

	// Limit of 4096 is larger than the tiny compressed payload, so the
	// before-decompression check passes and the after-decompression check refuses.
	dec, err := newDecoder(bytes.NewReader(raw), 4096)
	if err != nil {
		t.Fatalf("newDecoder: %v", err)
	}
	_, err = dec.Next()
	if err == nil || !strings.Contains(err.Error(), "decompressed block exceeds maximum") {
		t.Fatalf("got %v, want decompressed size limit error", err)
	}
	// Verify default NewDecoder configures MaxBlockBytes (256 MiB).
	defDec, err := NewDecoder(bytes.NewReader(raw))
	if err != nil {
		t.Fatalf("NewDecoder: %v", err)
	}
	if defDec.maxBlock != MaxBlockBytes || MaxBlockBytes != 256<<20 {
		t.Fatalf("default maxBlock=%d, MaxBlockBytes=%d, want %d", defDec.maxBlock, MaxBlockBytes, 256<<20)
	}
	if _, err := defDec.Next(); err != nil {
		t.Fatalf("valid message under MaxBlockBytes failed: %v", err)
	}
}

func TestDecodeBadSizeDoesNotAllocate(t *testing.T) {
	// Each input is tiny (< 1 KiB) yet claims a 200 MiB block, value, or huge
	// count. Decoding must fail without allocating what the bad size claims.
	huge := int64(200 << 20)
	cases := []struct {
		name string
		raw  []byte
	}{
		{
			name: "huge block size on short input",
			raw: func() []byte {
				b := encodeHeader(t, defaultEncodeOpts())
				b = appendLong(b, 1)
				b = appendLong(b, huge)
				return append(b, "short"...)
			}(),
		},
		{
			name: "huge block count on short block",
			raw: func() []byte {
				b := encodeHeader(t, defaultEncodeOpts())
				b = appendLong(b, 1<<50)
				b = appendLong(b, 4)
				b = append(b, 0, 0, 0, 0)
				return append(b, testSync[:]...)
			}(),
		},
		{
			name: "huge header value length on short input",
			raw: func() []byte {
				var b []byte
				b = append(b, avroMagic[:]...)
				b = appendLong(b, 1)
				b = appendString(b, "k")
				b = appendLong(b, huge)
				return append(b, "short"...)
			}(),
		},
		{
			name: "huge map count in attributes",
			raw: func() []byte {
				var body []byte
				body = appendString(body, "s")
				body = appendString(body, "m")
				body = appendLong(body, 0)
				body = appendLong(body, 1<<50)
				b := encodeHeader(t, defaultEncodeOpts())
				b = appendLong(b, 1)
				b = appendLong(b, int64(len(body)))
				b = append(b, body...)
				return append(b, testSync[:]...)
			}(),
		},
		{
			name: "huge bytes length inside block",
			raw: func() []byte {
				var body []byte
				body = appendString(body, "s")
				body = appendString(body, "m")
				body = appendLong(body, 0)
				body = appendLong(body, 0)
				body = appendLong(body, huge)
				b := encodeHeader(t, defaultEncodeOpts())
				b = appendLong(b, 1)
				b = appendLong(b, int64(len(body)))
				b = append(b, body...)
				return append(b, testSync[:]...)
			}(),
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			runtime.GC()
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			_, err := DecodeAll(bytes.NewReader(tc.raw))
			runtime.ReadMemStats(&after)
			if err == nil {
				t.Fatal("expected error, got nil")
			}
			allocBytes := after.TotalAlloc - before.TotalAlloc
			if allocBytes > 1<<20 {
				t.Fatalf("allocated %d bytes on %d-byte bad input", allocBytes, len(tc.raw))
			}
		})
	}
}

func FuzzDecode(f *testing.F) {
	// Build seeds without needing *testing.T helpers.
	msgs := sampleMessages()
	makeHeader := func(codec string, negMeta bool) []byte {
		var out []byte
		out = append(out, avroMagic[:]...)
		meta := []mapEntry{
			{key: "avro.schema", val: []byte(testSchema)},
			{key: "avro.codec", val: []byte(codec)},
		}
		if negMeta {
			out = appendMapNegative(out, meta)
		} else {
			out = appendMapPositive(out, meta)
		}
		return append(out, testSync[:]...)
	}
	var body []byte
	for _, m := range msgs {
		body = append(body, encodeMessage(m, false, true)...)
	}

	// Valid header-only file.
	hdr := makeHeader("null", false)
	f.Add(hdr)

	// Valid null-codec file.
	var validNull []byte
	validNull = append(validNull, hdr...)
	validNull = appendLong(validNull, int64(len(msgs)))
	validNull = appendLong(validNull, int64(len(body)))
	validNull = append(validNull, body...)
	validNull = append(validNull, testSync[:]...)
	f.Add(validNull)

	// Valid deflate-codec file with negative metadata map form.
	var comp bytes.Buffer
	if w, err := flate.NewWriter(&comp, flate.DefaultCompression); err == nil {
		_, _ = w.Write(body)
		_ = w.Close()
	}
	var validDeflate []byte
	validDeflate = append(validDeflate, makeHeader("deflate", true)...)
	validDeflate = appendLong(validDeflate, int64(len(msgs)))
	validDeflate = appendLong(validDeflate, int64(comp.Len()))
	validDeflate = append(validDeflate, comp.Bytes()...)
	validDeflate = append(validDeflate, testSync[:]...)
	f.Add(validDeflate)

	// Bad huge block size and huge count seeds.
	var hugeSize []byte
	hugeSize = append(hugeSize, hdr...)
	hugeSize = appendLong(hugeSize, 1)
	hugeSize = appendLong(hugeSize, 200<<20)
	f.Add(hugeSize)

	var hugeCount []byte
	hugeCount = append(hugeCount, hdr...)
	hugeCount = appendLong(hugeCount, 1<<50)
	hugeCount = appendLong(hugeCount, 2)
	hugeCount = append(hugeCount, 0, 0)
	hugeCount = append(hugeCount, testSync[:]...)
	f.Add(hugeCount)

	var hugeHeaderVal []byte
	hugeHeaderVal = append(hugeHeaderVal, avroMagic[:]...)
	hugeHeaderVal = appendLong(hugeHeaderVal, 1)
	hugeHeaderVal = appendString(hugeHeaderVal, "k")
	hugeHeaderVal = appendLong(hugeHeaderVal, 200<<20)
	f.Add(hugeHeaderVal)

	var hugeInnerBytes []byte
	var innerBody []byte
	innerBody = appendString(innerBody, "s")
	innerBody = appendString(innerBody, "m")
	innerBody = appendLong(innerBody, 0)
	innerBody = appendLong(innerBody, 0)
	innerBody = appendLong(innerBody, 200<<20)
	hugeInnerBytes = append(hugeInnerBytes, hdr...)
	hugeInnerBytes = appendLong(hugeInnerBytes, 1)
	hugeInnerBytes = appendLong(hugeInnerBytes, int64(len(innerBody)))
	hugeInnerBytes = append(hugeInnerBytes, innerBody...)
	hugeInnerBytes = append(hugeInnerBytes, testSync[:]...)
	f.Add(hugeInnerBytes)

	f.Add([]byte{})
	f.Add([]byte("Obj\x01\x80\x80\x80\x80\x80\x80\x80\x80\x80\x80\x80"))

	f.Fuzz(func(t *testing.T, data []byte) {
		_, _ = DecodeAll(bytes.NewReader(data))
	})
}
