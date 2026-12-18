package storetest

import (
	"context"
	"errors"
	"io"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// instant runs f in a bubble and requires that it takes no time.
func instant(t *testing.T, f func(*testing.T)) {
	t.Helper()
	bubble.Test(t, func(t *testing.T) {
		began := time.Now()
		f(t)
		if took := time.Since(began); took != 0 {
			t.Fatalf("took %v, want no time", took)
		}
	})
}

type stubClientStream struct {
	ctx         context.Context
	headerCalls atomic.Int32
	sendCalls   atomic.Int32
	closeCalls  atomic.Int32
	recvCalls   atomic.Int32
	headerMD    metadata.MD
	recvErrs    []error
}

func (s *stubClientStream) Header() (metadata.MD, error) {
	s.headerCalls.Add(1)
	if s.headerMD != nil {
		return s.headerMD, nil
	}
	<-s.ctx.Done()
	return nil, s.ctx.Err()
}

func (s *stubClientStream) Trailer() metadata.MD     { return nil }
func (s *stubClientStream) Context() context.Context { return s.ctx }

func (s *stubClientStream) CloseSend() error {
	s.closeCalls.Add(1)
	return nil
}

func (s *stubClientStream) SendMsg(any) error {
	s.sendCalls.Add(1)
	return nil
}

func (s *stubClientStream) RecvMsg(any) error {
	idx := int(s.recvCalls.Add(1)) - 1
	if idx < len(s.recvErrs) {
		return s.recvErrs[idx]
	}
	return io.EOF
}

func TestFaultStreamInterceptorInjectsAndCancelsWithoutBlockingHeader(t *testing.T) {
	instant(t, func(t *testing.T) {
		parentCtx, parentCancel := context.WithCancel(context.Background())
		defer parentCancel()

		wantErr := status.Error(codes.PermissionDenied, "injected")
		var underlying *stubClientStream
		var seenMethod string
		interceptor := FaultStreamInterceptor(func(ctx context.Context, method string, _ any) error {
			seenMethod = method
			if ctx != parentCtx {
				t.Errorf("onSend did not receive caller context")
			}
			return wantErr
		})

		st, err := interceptor(parentCtx, &grpc.StreamDesc{}, nil, "/google.spanner.v1.Spanner/ExecuteStreamingSql",
			func(sctx context.Context, _ *grpc.StreamDesc, _ *grpc.ClientConn, _ string, _ ...grpc.CallOption) (grpc.ClientStream, error) {
				underlying = &stubClientStream{ctx: sctx}
				return underlying, nil
			})
		if err != nil {
			t.Fatal(err)
		}
		if err := st.SendMsg("req"); err != nil {
			t.Fatalf("SendMsg: %v, want nil", err)
		}
		if seenMethod != "/google.spanner.v1.Spanner/ExecuteStreamingSql" {
			t.Fatalf("method = %q", seenMethod)
		}
		select {
		case <-underlying.ctx.Done():
		default:
			t.Fatal("underlying stream context was not canceled when error was supplied")
		}
		if parentCtx.Err() != nil {
			t.Fatalf("caller context was unexpectedly canceled: %v", parentCtx.Err())
		}
		if err := st.CloseSend(); err != nil {
			t.Fatalf("CloseSend: %v", err)
		}
		md, err := st.Header()
		if md != nil || err != nil {
			t.Fatalf("Header = (%v, %v), want (nil, nil)", md, err)
		}
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			_, _ = st.Header()
		}()
		var recvErr error
		go func() {
			defer wg.Done()
			recvErr = st.RecvMsg(nil)
		}()
		wg.Wait()
		if !errors.Is(recvErr, wantErr) {
			t.Fatalf("RecvMsg = %v, want %v", recvErr, wantErr)
		}
		if underlying.sendCalls.Load() != 0 || underlying.closeCalls.Load() != 0 ||
			underlying.headerCalls.Load() != 0 || underlying.recvCalls.Load() != 0 {
			t.Fatalf("underlying stream was touched after injection: send=%d close=%d header=%d recv=%d",
				underlying.sendCalls.Load(), underlying.closeCalls.Load(),
				underlying.headerCalls.Load(), underlying.recvCalls.Load())
		}
	})
}

func TestFaultStreamInterceptorPassThroughCancelsOnEOF(t *testing.T) {
	instant(t, func(t *testing.T) {
		parentCtx, parentCancel := context.WithCancel(context.Background())
		defer parentCancel()

		wantMD := metadata.Pairs("k", "v")
		var underlying *stubClientStream
		interceptor := FaultStreamInterceptor(func(context.Context, string, any) error { return nil })
		st, err := interceptor(parentCtx, &grpc.StreamDesc{}, nil, "/google.spanner.v1.Spanner/StreamingRead",
			func(sctx context.Context, _ *grpc.StreamDesc, _ *grpc.ClientConn, _ string, _ ...grpc.CallOption) (grpc.ClientStream, error) {
				underlying = &stubClientStream{ctx: sctx, headerMD: wantMD, recvErrs: []error{nil, io.EOF}}
				return underlying, nil
			})
		if err != nil {
			t.Fatal(err)
		}
		if err := st.SendMsg("req"); err != nil {
			t.Fatal(err)
		}
		if err := st.CloseSend(); err != nil {
			t.Fatal(err)
		}
		md, err := st.Header()
		if err != nil || len(md.Get("k")) != 1 || md.Get("k")[0] != "v" {
			t.Fatalf("Header = (%v, %v), want %v", md, err, wantMD)
		}
		if err := st.RecvMsg(nil); err != nil {
			t.Fatalf("first RecvMsg: %v", err)
		}
		if underlying.ctx.Err() != nil {
			t.Fatalf("underlying stream canceled before EOF: %v", underlying.ctx.Err())
		}
		if err := st.RecvMsg(nil); !errors.Is(err, io.EOF) {
			t.Fatalf("second RecvMsg: %v, want EOF", err)
		}
		if underlying.ctx.Err() == nil {
			t.Fatal("underlying stream context was not canceled after EOF")
		}
		if parentCtx.Err() != nil {
			t.Fatalf("caller context was unexpectedly canceled: %v", parentCtx.Err())
		}
	})
}
