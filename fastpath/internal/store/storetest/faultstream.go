package storetest

import (
	"context"
	"sync"

	"google.golang.org/grpc"
	"google.golang.org/grpc/metadata"
)

// FaultStream wraps a gRPC ClientStream and injects a receiver-side error from
// RecvMsg when onSend returns a non-nil error. Once an error is supplied, it
// cancels the underlying stream's context (so the server stream cannot remain
// open) and returns nil, nil from Header (matching gRPC's terminal-error
// contract, since Spanner v1.88 calls Header unconditionally on StreamingRead
// and ExecuteStreamingSql before reading).
type FaultStream struct {
	grpc.ClientStream
	ctx    context.Context
	cancel context.CancelFunc
	onSend func(context.Context, any) error
	mu     sync.Mutex
	inject error
}

// WrapFaultStream returns a FaultStream wrapping st. cancel ends st's stream
// context once an injected error is supplied or the underlying stream finishes.
func WrapFaultStream(ctx context.Context, cancel context.CancelFunc, st grpc.ClientStream,
	onSend func(context.Context, any) error) *FaultStream {
	return &FaultStream{
		ClientStream: st,
		ctx:          ctx,
		cancel:       cancel,
		onSend:       onSend,
	}
}

// FaultStreamInterceptor returns a stream interceptor that wraps streams with
// FaultStream when onSend is non-nil. Each wrapped stream receives a child
// context canceled when onSend supplies an error or when the stream ends.
func FaultStreamInterceptor(onSend func(ctx context.Context, method string, msg any) error) grpc.StreamClientInterceptor {
	return func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		if onSend == nil {
			return streamer(ctx, desc, cc, method, opts...)
		}
		streamCtx, cancel := context.WithCancel(ctx)
		st, err := streamer(streamCtx, desc, cc, method, opts...)
		if err != nil {
			cancel()
			return st, err
		}
		return WrapFaultStream(ctx, cancel, st, func(c context.Context, m any) error {
			return onSend(c, method, m)
		}), nil
	}
}

// Header returns nil, nil once an error has been injected so callers waiting on
// response headers before RecvMsg do not block on a suppressed request.
func (s *FaultStream) Header() (metadata.MD, error) {
	s.mu.Lock()
	injected := s.inject != nil
	s.mu.Unlock()
	if injected {
		return nil, nil
	}
	return s.ClientStream.Header()
}

// SendMsg records an error returned by onSend, cancels the underlying stream's
// context, and suppresses forwarding the request so RecvMsg returns the error.
func (s *FaultStream) SendMsg(m any) error {
	if s.onSend != nil {
		if err := s.onSend(s.ctx, m); err != nil {
			s.mu.Lock()
			s.inject = err
			s.mu.Unlock()
			if s.cancel != nil {
				s.cancel()
			}
			return nil
		}
	}
	err := s.ClientStream.SendMsg(m)
	if err != nil && s.cancel != nil {
		s.cancel()
	}
	return err
}

// CloseSend succeeds without forwarding once an error has been injected.
func (s *FaultStream) CloseSend() error {
	s.mu.Lock()
	injected := s.inject != nil
	s.mu.Unlock()
	if injected {
		return nil
	}
	return s.ClientStream.CloseSend()
}

// RecvMsg returns the injected error when present, otherwise delegates and
// cancels the wrapped stream's context once the underlying stream terminates.
func (s *FaultStream) RecvMsg(m any) error {
	s.mu.Lock()
	err := s.inject
	s.mu.Unlock()
	if err != nil {
		return err
	}
	err = s.ClientStream.RecvMsg(m)
	if err != nil && s.cancel != nil {
		s.cancel()
	}
	return err
}
