// Package archive reads Pub/Sub settle log archives from Cloud Storage and
// reads the archive subscription's lag metric from Cloud Monitoring.
package archive

import (
	"bufio"
	"bytes"
	"compress/flate"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"strings"
	"time"
	"unicode/utf8"
)

// MaxBlockBytes caps the size of one Avro data block, both as stored and after
// decompression.
const MaxBlockBytes = 256 << 20

const (
	avroSyncSize     = 16
	avroRecordName   = "PubsubMessageWithMetadata"
	codecNull        = "null"
	codecDeflate     = "deflate"
	readChunkBytes   = 4096
	maxVarintBytes64 = 10
)

var avroMagic = [4]byte{'O', 'b', 'j', 1}

// Message is one Pub/Sub message decoded from a Cloud Storage Avro archive file.
type Message struct {
	SubscriptionName string
	MessageID        string
	PublishTime      time.Time
	Attributes       map[string]string
	Data             []byte
}

// Decoder reads Pub/Sub messages one at a time from an Avro 1.11 object
// container file matching Pub/Sub's PubsubMessageWithMetadata schema.
type Decoder struct {
	br        *bufio.Reader
	codec     string
	sync      [avroSyncSize]byte
	maxBlock  int64
	block     []byte
	pos       int
	blockLeft int64
	err       error
}

// NewDecoder reads and validates the Avro header from r.
func NewDecoder(r io.Reader) (*Decoder, error) {
	return newDecoder(r, MaxBlockBytes)
}

func newDecoder(r io.Reader, maxBlock int64) (*Decoder, error) {
	if r == nil {
		return nil, errors.New("archive: nil reader")
	}
	if maxBlock <= 0 {
		return nil, fmt.Errorf("archive: max block size %d must be positive", maxBlock)
	}
	br := bufio.NewReader(r)

	var magic [4]byte
	if _, err := io.ReadFull(br, magic[:]); err != nil {
		return nil, fmt.Errorf("archive: read avro magic: %w", err)
	}
	if magic != avroMagic {
		return nil, fmt.Errorf("archive: bad avro magic %q, want %q", magic[:], avroMagic[:])
	}

	meta, err := readHeaderMeta(br, maxBlock)
	if err != nil {
		return nil, err
	}

	codec := codecNull
	if rawCodec, ok := meta["avro.codec"]; ok {
		codec = string(rawCodec)
		if codec != codecNull && codec != codecDeflate {
			return nil, fmt.Errorf("archive: unsupported avro.codec %q", codec)
		}
	}

	rawSchema, ok := meta["avro.schema"]
	if !ok {
		return nil, errors.New("archive: header metadata has no avro.schema")
	}
	if err := validateSchema(rawSchema); err != nil {
		return nil, err
	}

	var syncMarker [avroSyncSize]byte
	if _, err := io.ReadFull(br, syncMarker[:]); err != nil {
		return nil, fmt.Errorf("archive: read header sync marker: %w", err)
	}

	return &Decoder{
		br:       br,
		codec:    codec,
		sync:     syncMarker,
		maxBlock: maxBlock,
	}, nil
}

// Next returns the next message in the file, or io.EOF at the end of a
// complete file.
func (d *Decoder) Next() (Message, error) {
	if d.err != nil {
		return Message{}, d.err
	}
	for d.blockLeft == 0 {
		if err := d.loadBlock(); err != nil {
			d.err = err
			return Message{}, err
		}
	}
	msg, err := d.decodeMessage()
	if err != nil {
		d.err = err
		return Message{}, err
	}
	d.blockLeft--
	if d.blockLeft == 0 && d.pos != len(d.block) {
		d.err = fmt.Errorf("archive: %d unread bytes left in block after last message", len(d.block)-d.pos)
		return Message{}, d.err
	}
	return msg, nil
}

// DecodeAll reads and returns every message from an Avro object container file.
func DecodeAll(r io.Reader) ([]Message, error) {
	dec, err := NewDecoder(r)
	if err != nil {
		return nil, err
	}
	var out []Message
	for {
		msg, err := dec.Next()
		if err == io.EOF { //nolint:errorlint // a wrapped one is a fault inside the file
			return out, nil
		}
		if err != nil {
			return nil, err
		}
		out = append(out, msg)
	}
}

// loadBlock reads the next block. It returns io.EOF itself only where the file
// ends between two blocks: an end inside one is io.ErrUnexpectedEOF, so that no
// caller takes a cut file for a complete one.
func (d *Decoder) loadBlock() error {
	count, err := readLong(d.br)
	if err == io.EOF { //nolint:errorlint // a wrapped one is a reader's fault, and not the file's end
		return io.EOF
	}
	if err != nil {
		return fmt.Errorf("archive: read block count: %w", err)
	}
	if count < 0 {
		return fmt.Errorf("archive: block count %d is negative", count)
	}

	size, err := readLong(d.br)
	if errors.Is(err, io.EOF) {
		return fmt.Errorf("archive: file ended before block size: %w", io.ErrUnexpectedEOF)
	}
	if err != nil {
		return fmt.Errorf("archive: read block size: %w", err)
	}
	if size < 0 {
		return fmt.Errorf("archive: block size %d is negative", size)
	}
	if size > d.maxBlock {
		return fmt.Errorf("archive: block size %d exceeds maximum %d", size, d.maxBlock)
	}

	raw, err := readExact(d.br, size)
	if err != nil {
		return fmt.Errorf("archive: read block data (%d bytes): %w", size, err)
	}

	var marker [avroSyncSize]byte
	if _, err := io.ReadFull(d.br, marker[:]); err != nil {
		if errors.Is(err, io.EOF) {
			err = io.ErrUnexpectedEOF
		}
		return fmt.Errorf("archive: read block sync marker: %w", err)
	}
	if marker != d.sync {
		return fmt.Errorf("archive: block sync marker %x does not match header %x", marker, d.sync)
	}

	data := raw
	if d.codec == codecDeflate {
		data, err = decompressDeflate(raw, d.maxBlock)
		if err != nil {
			return err
		}
	}

	if count == 0 && len(data) != 0 {
		return fmt.Errorf("archive: block with 0 messages has %d unread bytes", len(data))
	}

	d.block = data
	d.pos = 0
	d.blockLeft = count
	return nil
}

func (d *Decoder) decodeMessage() (Message, error) {
	sr := sliceReader{data: d.block, pos: d.pos}

	subName, err := sr.readString()
	if err != nil {
		return Message{}, fmt.Errorf("archive: read subscription_name: %w", err)
	}
	msgID, err := sr.readString()
	if err != nil {
		return Message{}, fmt.Errorf("archive: read message_id: %w", err)
	}
	pubMicros, err := sr.readLong()
	if err != nil {
		return Message{}, fmt.Errorf("archive: read publish_time: %w", err)
	}
	attrs, err := sr.readStringMap()
	if err != nil {
		return Message{}, fmt.Errorf("archive: read attributes: %w", err)
	}
	data, err := sr.readBytes()
	if err != nil {
		return Message{}, fmt.Errorf("archive: read data: %w", err)
	}

	d.pos = sr.pos
	return Message{
		SubscriptionName: subName,
		MessageID:        msgID,
		PublishTime:      time.UnixMicro(pubMicros).UTC(),
		Attributes:       attrs,
		Data:             bytes.Clone(data),
	}, nil
}

// limitedReader bounds total bytes read while keeping io.ByteReader support
// for varint decoding in the Avro header.
type limitedReader struct {
	r    *bufio.Reader
	left int64
	what string
}

func (l *limitedReader) ReadByte() (byte, error) {
	if l.left <= 0 {
		return 0, fmt.Errorf("archive: %s exceeds limit", l.what)
	}
	b, err := l.r.ReadByte()
	if err != nil {
		return 0, err
	}
	l.left--
	return b, nil
}

func (l *limitedReader) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	if l.left <= 0 {
		return 0, io.EOF
	}
	if int64(len(p)) > l.left {
		p = p[:l.left]
	}
	n, err := l.r.Read(p)
	l.left -= int64(n)
	return n, err
}

func readHeaderMeta(br *bufio.Reader, limit int64) (map[string][]byte, error) {
	lr := &limitedReader{r: br, left: limit, what: "header metadata"}
	meta := map[string][]byte{}
	for {
		count, err := readLong(lr)
		if errors.Is(err, io.EOF) {
			return nil, fmt.Errorf("archive: header metadata truncated: %w", io.ErrUnexpectedEOF)
		}
		if err != nil {
			return nil, fmt.Errorf("archive: read header metadata count: %w", err)
		}
		if count == 0 {
			return meta, nil
		}

		var after int64
		hasBlockSize := false
		if count < 0 {
			if count == math.MinInt64 {
				return nil, fmt.Errorf("archive: header metadata block count %d overflows", count)
			}
			count = -count
			blockSize, err := readLong(lr)
			if errors.Is(err, io.EOF) {
				return nil, fmt.Errorf("archive: header metadata block size truncated: %w", io.ErrUnexpectedEOF)
			}
			if err != nil {
				return nil, fmt.Errorf("archive: read header metadata block size: %w", err)
			}
			if blockSize < 0 {
				return nil, fmt.Errorf("archive: header metadata block size %d is negative", blockSize)
			}
			if blockSize > lr.left {
				return nil, fmt.Errorf("archive: header metadata block size %d exceeds remaining limit %d", blockSize, lr.left)
			}
			after = lr.left - blockSize
			lr.left = blockSize
			hasBlockSize = true
		}

		for range count {
			kLen, err := readLong(lr)
			if errors.Is(err, io.EOF) {
				return nil, fmt.Errorf("archive: header metadata key truncated: %w", io.ErrUnexpectedEOF)
			}
			if err != nil {
				return nil, fmt.Errorf("archive: read header metadata key length: %w", err)
			}
			if kLen < 0 || kLen > lr.left {
				return nil, fmt.Errorf("archive: header metadata key length %d out of range", kLen)
			}
			kBytes, err := readExact(lr, kLen)
			if err != nil {
				return nil, fmt.Errorf("archive: read header metadata key: %w", err)
			}
			if !utf8.Valid(kBytes) {
				return nil, errors.New("archive: header metadata key is not valid UTF-8")
			}

			vLen, err := readLong(lr)
			if errors.Is(err, io.EOF) {
				return nil, fmt.Errorf("archive: header metadata value truncated: %w", io.ErrUnexpectedEOF)
			}
			if err != nil {
				return nil, fmt.Errorf("archive: read header metadata value length: %w", err)
			}
			if vLen < 0 || vLen > lr.left {
				return nil, fmt.Errorf("archive: header metadata value length %d out of range", vLen)
			}
			vBytes, err := readExact(lr, vLen)
			if err != nil {
				return nil, fmt.Errorf("archive: read header metadata value: %w", err)
			}

			key := string(kBytes)
			if _, exists := meta[key]; exists {
				return nil, fmt.Errorf("archive: duplicate header metadata key %q", key)
			}
			meta[key] = vBytes
		}

		if hasBlockSize {
			if lr.left != 0 {
				return nil, fmt.Errorf("archive: %d unread bytes left in header metadata map block", lr.left)
			}
			lr.left = after
		}
	}
}

// readExact reads n bytes from r without preallocating n bytes, so a bogus size
// in a short input never triggers a large allocation.
func readExact(r io.Reader, n int64) ([]byte, error) {
	if n == 0 {
		return []byte{}, nil
	}
	buf := make([]byte, 0, min(n, readChunkBytes))
	lr := io.LimitReader(r, n)
	var chunk [readChunkBytes]byte
	for {
		k, err := lr.Read(chunk[:])
		if k > 0 {
			buf = append(buf, chunk[:k]...)
		}
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, err
		}
	}
	if int64(len(buf)) != n {
		return nil, io.ErrUnexpectedEOF
	}
	return buf, nil
}

func decompressDeflate(raw []byte, limit int64) ([]byte, error) {
	br := bytes.NewReader(raw)
	fr := flate.NewReader(br)
	lr := io.LimitReader(fr, limit+1)
	buf := make([]byte, 0, min(limit, readChunkBytes))
	var chunk [readChunkBytes]byte
	for {
		k, err := lr.Read(chunk[:])
		if k > 0 {
			buf = append(buf, chunk[:k]...)
			if int64(len(buf)) > limit {
				_ = fr.Close()
				return nil, fmt.Errorf("archive: decompressed block exceeds maximum %d bytes", limit)
			}
		}
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			_ = fr.Close()
			return nil, fmt.Errorf("archive: decompress deflate block: %w", err)
		}
	}
	if err := fr.Close(); err != nil {
		return nil, fmt.Errorf("archive: close deflate reader: %w", err)
	}
	if br.Len() != 0 {
		return nil, fmt.Errorf("archive: %d trailing bytes after deflate stream", br.Len())
	}
	return buf, nil
}

func readLong(r io.ByteReader) (int64, error) {
	var u uint64
	var shift uint
	for i := range maxVarintBytes64 {
		b, err := r.ReadByte()
		if err != nil {
			if i > 0 && errors.Is(err, io.EOF) {
				return 0, io.ErrUnexpectedEOF
			}
			return 0, err
		}
		if i == maxVarintBytes64-1 && b > 1 {
			return 0, errors.New("avro varint too long")
		}
		if b < 0x80 {
			u |= uint64(b) << shift
			return int64((u >> 1) ^ -(u & 1)), nil
		}
		u |= uint64(b&0x7f) << shift
		shift += 7
	}
	return 0, errors.New("avro varint too long")
}

type sliceReader struct {
	data []byte
	pos  int
}

func (s *sliceReader) readLong() (int64, error) {
	var u uint64
	var shift uint
	for i := range maxVarintBytes64 {
		if s.pos >= len(s.data) {
			return 0, io.ErrUnexpectedEOF
		}
		b := s.data[s.pos]
		s.pos++
		if i == maxVarintBytes64-1 && b > 1 {
			return 0, errors.New("avro varint too long")
		}
		if b < 0x80 {
			u |= uint64(b) << shift
			return int64((u >> 1) ^ -(u & 1)), nil
		}
		u |= uint64(b&0x7f) << shift
		shift += 7
	}
	return 0, errors.New("avro varint too long")
}

func (s *sliceReader) readBytes() ([]byte, error) {
	n, err := s.readLong()
	if err != nil {
		return nil, err
	}
	if n < 0 {
		return nil, fmt.Errorf("negative byte length %d", n)
	}
	rem := int64(len(s.data) - s.pos)
	if n > rem {
		return nil, fmt.Errorf("byte length %d exceeds remaining %d bytes: %w", n, rem, io.ErrUnexpectedEOF)
	}
	out := s.data[s.pos : s.pos+int(n)]
	s.pos += int(n)
	return out, nil
}

func (s *sliceReader) readString() (string, error) {
	b, err := s.readBytes()
	if err != nil {
		return "", err
	}
	if !utf8.Valid(b) {
		return "", errors.New("string is not valid UTF-8")
	}
	return string(b), nil
}

func (s *sliceReader) readStringMap() (map[string]string, error) {
	out := map[string]string{}
	for {
		count, err := s.readLong()
		if err != nil {
			return nil, err
		}
		if count == 0 {
			return out, nil
		}
		sub := s
		var blockEnd int
		if count < 0 {
			if count == math.MinInt64 {
				return nil, fmt.Errorf("map block count %d overflows", count)
			}
			count = -count
			blockSize, err := s.readLong()
			if err != nil {
				return nil, err
			}
			if blockSize < 0 {
				return nil, fmt.Errorf("negative map block size %d", blockSize)
			}
			rem := int64(len(s.data) - s.pos)
			if blockSize > rem {
				return nil, fmt.Errorf("map block size %d exceeds remaining %d bytes: %w", blockSize, rem, io.ErrUnexpectedEOF)
			}
			blockEnd = s.pos + int(blockSize)
			sub = &sliceReader{data: s.data[:blockEnd], pos: s.pos}
		}
		for range count {
			k, err := sub.readString()
			if err != nil {
				return nil, err
			}
			v, err := sub.readString()
			if err != nil {
				return nil, err
			}
			if _, exists := out[k]; exists {
				return nil, fmt.Errorf("duplicate map key %q", k)
			}
			out[k] = v
		}
		if sub != s {
			if sub.pos != blockEnd {
				return nil, fmt.Errorf("%d unread bytes left in map block", blockEnd-sub.pos)
			}
			s.pos = blockEnd
		}
	}
}

func validateSchema(raw []byte) error {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return fmt.Errorf("archive: avro.schema must be a JSON object, saw %q", snippet(raw))
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	var doc map[string]json.RawMessage
	if err := dec.Decode(&doc); err != nil {
		return fmt.Errorf("archive: parse avro.schema JSON: %w", err)
	}
	var extra any
	if err := dec.Decode(&extra); !errors.Is(err, io.EOF) {
		return errors.New("archive: trailing tokens after avro.schema JSON")
	}

	typ, err := decodeJSONString(doc["type"])
	if err != nil || typ != "record" {
		return fmt.Errorf("archive: avro.schema type is %q, want %q", snippet(doc["type"]), "record")
	}
	name, err := decodeJSONString(doc["name"])
	if err != nil || !isRecordName(name) {
		return fmt.Errorf("archive: avro.schema name is %q, want %q", snippet(doc["name"]), avroRecordName)
	}
	if rawNS, ok := doc["namespace"]; ok {
		if _, err := decodeJSONString(rawNS); err != nil {
			return fmt.Errorf("archive: avro.schema namespace must be a string, saw %q", snippet(rawNS))
		}
	}
	if rawDoc, ok := doc["doc"]; ok {
		if _, err := decodeJSONString(rawDoc); err != nil {
			return fmt.Errorf("archive: avro.schema doc must be a string, saw %q", snippet(rawDoc))
		}
	}

	fieldsRaw := bytes.TrimSpace(doc["fields"])
	if len(fieldsRaw) == 0 || fieldsRaw[0] != '[' {
		return fmt.Errorf("archive: avro.schema fields must be a JSON array, saw %q", snippet(doc["fields"]))
	}
	var fields []json.RawMessage
	if err := json.Unmarshal(fieldsRaw, &fields); err != nil {
		return fmt.Errorf("archive: parse avro.schema fields: %w", err)
	}
	wantFields := []struct {
		name  string
		check func(json.RawMessage) error
	}{
		{"subscription_name", func(r json.RawMessage) error { return checkPrimitiveSchema(r, "string") }},
		{"message_id", func(r json.RawMessage) error { return checkPrimitiveSchema(r, "string") }},
		{"publish_time", checkTimestampMicrosSchema},
		{"attributes", checkStringMapSchema},
		{"data", func(r json.RawMessage) error { return checkPrimitiveSchema(r, "bytes") }},
	}
	if len(fields) != len(wantFields) {
		return fmt.Errorf("archive: avro.schema has %d fields, want %d", len(fields), len(wantFields))
	}
	for i, want := range wantFields {
		fObj, err := decodeJSONObject(fields[i])
		if err != nil {
			return fmt.Errorf("archive: avro.schema field %d must be a JSON object, saw %q", i, snippet(fields[i]))
		}
		fName, err := decodeJSONString(fObj["name"])
		if err != nil || fName != want.name {
			return fmt.Errorf("archive: avro.schema field %d name is %q, want %q", i, snippet(fObj["name"]), want.name)
		}
		if rawDoc, ok := fObj["doc"]; ok {
			if _, err := decodeJSONString(rawDoc); err != nil {
				return fmt.Errorf("archive: avro.schema field %q doc must be a string, saw %q", want.name, snippet(rawDoc))
			}
		}
		if err := want.check(fObj["type"]); err != nil {
			return fmt.Errorf("archive: avro.schema field %q: %w", want.name, err)
		}
	}
	return nil
}

func isRecordName(name string) bool {
	if name == avroRecordName {
		return true
	}
	dot := strings.LastIndexByte(name, '.')
	return dot > 0 && name[dot+1:] == avroRecordName
}

func checkPrimitiveSchema(raw json.RawMessage, want string) error {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return fmt.Errorf("missing type, want %q", want)
	}
	if trimmed[0] == '"' {
		got, err := decodeJSONString(trimmed)
		if err != nil || got != want {
			return fmt.Errorf("type is %q, want %q", snippet(trimmed), want)
		}
		return nil
	}
	obj, err := decodeJSONObject(trimmed)
	if err != nil {
		return fmt.Errorf("type is %q, want %q", snippet(trimmed), want)
	}
	got, err := decodeJSONString(obj["type"])
	if err != nil || got != want {
		return fmt.Errorf("type is %q, want %q", snippet(trimmed), want)
	}
	if lt, ok := obj["logicalType"]; ok {
		return fmt.Errorf("unexpected logicalType %q on %s", snippet(lt), want)
	}
	for _, forbidden := range []string{"fields", "items", "values", "symbols", "size"} {
		if _, ok := obj[forbidden]; ok {
			return fmt.Errorf("unexpected %q property on %s type", forbidden, want)
		}
	}
	return nil
}

func checkTimestampMicrosSchema(raw json.RawMessage) error {
	obj, err := decodeJSONObject(raw)
	if err != nil {
		return fmt.Errorf("type is %q, want long with logicalType timestamp-micros", snippet(raw))
	}
	gotType, err := decodeJSONString(obj["type"])
	if err != nil || gotType != "long" {
		return fmt.Errorf("type is %q, want long with logicalType timestamp-micros", snippet(raw))
	}
	gotLogical, err := decodeJSONString(obj["logicalType"])
	if err != nil || gotLogical != "timestamp-micros" {
		return fmt.Errorf("logicalType is %q, want timestamp-micros", snippet(obj["logicalType"]))
	}
	return nil
}

func checkStringMapSchema(raw json.RawMessage) error {
	obj, err := decodeJSONObject(raw)
	if err != nil {
		return fmt.Errorf("type is %q, want map of string", snippet(raw))
	}
	gotType, err := decodeJSONString(obj["type"])
	if err != nil || gotType != "map" {
		return fmt.Errorf("type is %q, want map of string", snippet(raw))
	}
	if lt, ok := obj["logicalType"]; ok {
		return fmt.Errorf("unexpected logicalType %q on map", snippet(lt))
	}
	if err := checkPrimitiveSchema(obj["values"], "string"); err != nil {
		return fmt.Errorf("map values: %w", err)
	}
	return nil
}

func decodeJSONString(raw json.RawMessage) (string, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '"' {
		return "", errors.New("not a JSON string")
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err != nil {
		return "", err
	}
	return s, nil
}

func decodeJSONObject(raw json.RawMessage) (map[string]json.RawMessage, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return nil, errors.New("not a JSON object")
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(trimmed, &obj); err != nil {
		return nil, err
	}
	return obj, nil
}

func snippet(b []byte) string {
	const maxLen = 80
	s := string(bytes.TrimSpace(b))
	if len(s) > maxLen {
		return s[:maxLen] + "..."
	}
	return s
}
