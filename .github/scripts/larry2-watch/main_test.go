package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"github.com/gogo/protobuf/proto"
	"github.com/moby/swarmkit/v2/api"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func task(id string, state api.TaskState) *api.Task {
	return &api.Task{ID: id, Meta: api.Meta{Version: api.Version{Index: 100}}, ServiceID: "larry2", Status: api.TaskStatus{State: state}, DesiredState: api.TaskStateRemove}
}
func TestTerminalProof(t *testing.T) {
	for _, state := range []api.TaskState{api.TaskStateRunning, api.TaskStateStarting, api.TaskStateOrphaned} {
		if terminal(task("t", state)) {
			t.Fatal("live or orphaned task accepted")
		}
	}
	if !terminal(task("t", api.TaskStateShutdown)) {
		t.Fatal("shutdown not accepted")
	}
	e := &evidence{tasks: map[string]record{}, service: "larry2", version: 10, initialized: true}
	e.noteTask(task("original", api.TaskStateRunning), 10, false)
	e.noteTask(task("replacement", api.TaskStateRunning), 11, false)
	e.noteTask(task("original", api.TaskStateFailed), 12, true)
	if ready, _ := e.status(10); ready {
		t.Fatal("replacement ignored")
	}
	e.noteTask(task("replacement", api.TaskStateShutdown), 13, true)
	e.version = 13
	if ready, bad := e.status(13); !ready || bad != "" {
		t.Fatal("terminal removals lost")
	}
	e.noteTask(task("orphan", api.TaskStateOrphaned), 14, true)
	if _, bad := e.status(13); bad == "" {
		t.Fatal("orphaned removal accepted")
	}
}
func TestAllocatorMetadataNotLiveness(t *testing.T) {
	old := &api.Node{ID: "node", Status: api.NodeStatus{State: api.NodeStatus_READY}}
	current := proto.Clone(old).(*api.Node)
	current.Meta.Version.Index = 20
	current.Attachments = []*api.NetworkAttachment{{Network: &api.Network{ID: "network"}}}
	if !allocatorOnly(old, current) {
		t.Fatal("allocator update rejected")
	}
	current.Status.State = api.NodeStatus_DOWN
	if allocatorOnly(old, current) {
		t.Fatal("disconnect ignored")
	}
	current.Status.State = api.NodeStatus_READY
	current.Spec.Annotations.Name = "changed"
	if allocatorOnly(old, current) {
		t.Fatal("non-allocator change ignored")
	}
}
func TestVersionBarrierAndStreamFailure(t *testing.T) {
	e := &evidence{tasks: map[string]record{}, service: "larry2", version: 10, initialized: true}
	if ready, _ := e.status(11); ready {
		t.Fatal("catch-up skipped")
	}
	e.bad = "stream_lost"
	if ready, bad := e.status(10); ready || bad == "" {
		t.Fatal("stream failure ignored")
	}
}

func TestOrderedWatchRetainsReapedTerminalTask(t *testing.T) {
	e := &evidence{tasks: map[string]record{}, service: "larry2", initialized: true, version: 100}
	e.noteTask(task("old", api.TaskStateRunning), 10, false)
	e.apply(&api.WatchMessage{Version: &api.Version{Index: 100}, Events: []*api.WatchMessage_Event{{Action: api.WatchActionKindRemove, Object: &api.Object{Object: &api.Object_Task{Task: task("old", api.TaskStateShutdown)}}}}})
	if ready, bad := e.status(100); !ready || bad != "" {
		t.Fatal("filtered commit jump or terminal removal rejected")
	}
	// Older list snapshots cannot overwrite newer ordered terminal evidence.
	e.noteTask(task("old", api.TaskStateRunning), 99, false)
	if ready, _ := e.status(100); !ready {
		t.Fatal("stale snapshot replaced event")
	}
	e.apply(&api.WatchMessage{Version: &api.Version{Index: 101}, Events: []*api.WatchMessage_Event{{Action: api.WatchActionKindRemove, Object: &api.Object{Object: &api.Object_Task{Task: task("missing", api.TaskStateRunning)}}}}})
	if _, bad := e.status(101); bad != "unconfirmed_removal" {
		t.Fatal("unconfirmed GC accepted")
	}
}
func TestDisconnectThenRecoveryIsStillRejected(t *testing.T) {
	e := &evidence{tasks: map[string]record{}, service: "larry2", initialized: true}
	ready := &api.Node{ID: "n", Status: api.NodeStatus{State: api.NodeStatus_READY}}
	down := proto.Clone(ready).(*api.Node)
	down.Status.State = api.NodeStatus_DOWN
	for i, pair := range [][2]*api.Node{{ready, down}, {down, ready}} {
		e.apply(&api.WatchMessage{Version: &api.Version{Index: uint64(i + 10)}, Events: []*api.WatchMessage_Event{{Action: api.WatchActionKindUpdate, Object: &api.Object{Object: &api.Object_Node{Node: pair[1]}}, OldObject: &api.Object{Object: &api.Object_Node{Node: pair[0]}}}}})
	}
	if _, bad := e.status(11); bad != "node_change" {
		t.Fatal("Ready/Down/Ready hidden")
	}
}

type fakeControl struct {
	api.ControlClient
	tasks    []*api.Task
	replicas uint64
}

func (c fakeControl) ListTasks(context.Context, *api.ListTasksRequest, ...grpc.CallOption) (*api.ListTasksResponse, error) {
	return &api.ListTasksResponse{Tasks: c.tasks}, nil
}
func (c fakeControl) ListNodes(context.Context, *api.ListNodesRequest, ...grpc.CallOption) (*api.ListNodesResponse, error) {
	return &api.ListNodesResponse{Nodes: []*api.Node{{ID: "node", Status: api.NodeStatus{State: api.NodeStatus_READY}}}}, nil
}
func (c fakeControl) GetService(context.Context, *api.GetServiceRequest, ...grpc.CallOption) (*api.GetServiceResponse, error) {
	return &api.GetServiceResponse{Service: &api.Service{ID: "larry2", Meta: api.Meta{Version: api.Version{Index: 20}}, Spec: api.ServiceSpec{Annotations: api.Annotations{Name: "larry2_core"}, Mode: &api.ServiceSpec_Replicated{Replicated: &api.ReplicatedService{Replicas: c.replicas}}}}}, nil
}
func TestSnapshotRequiresInitializedOrderedEvidence(t *testing.T) {
	e := &evidence{tasks: map[string]record{}, service: "larry2", version: 20}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Millisecond)
	defer cancel()
	c := fakeControl{tasks: []*api.Task{task("old", api.TaskStateShutdown)}}
	if r := awaitFence(ctx, e, 20); r.Stopped {
		t.Fatal("initial snapshot omitted")
	}
	if r := snapshot(context.Background(), c, e); !r.OK {
		t.Fatal("initial snapshot failed")
	}
	if r := awaitFence(context.Background(), e, 20); !r.Stopped {
		t.Fatal("terminal snapshot not accepted")
	}
	c.tasks[0].DesiredState = api.TaskStateRunning
	if r := snapshot(context.Background(), c, e); !r.OK {
		t.Fatal("snapshot failed")
	}
	ctx2, cancel2 := context.WithTimeout(context.Background(), 5*time.Millisecond)
	defer cancel2()
	if r := awaitFence(ctx2, e, 20); r.Stopped {
		t.Fatal("desired-running task accepted")
	}
}

func TestNilBatchWaitsForExactServiceFence(t *testing.T) {
	e := &evidence{tasks: map[string]record{}, service: "larry2", initialized: true}
	e.noteTask(task("old", api.TaskStateRunning), 10, false)
	e.apply(&api.WatchMessage{Events: []*api.WatchMessage_Event{{Action: api.WatchActionKindRemove, Object: &api.Object{Object: &api.Object_Task{Task: task("old", api.TaskStateShutdown)}}}}})
	if ready, bad := e.status(30); ready || bad != "" {
		t.Fatal("nil batch rejected or fence skipped")
	}
	e.apply(&api.WatchMessage{Events: []*api.WatchMessage_Event{{Action: api.WatchActionKindUpdate, Object: &api.Object{Object: &api.Object_Service{Service: &api.Service{ID: "larry2", Meta: api.Meta{Version: api.Version{Index: 30}}}}}}}})
	if ready, bad := e.status(30); !ready || bad != "" {
		t.Fatal("exact service fence not accepted")
	}
}

type ackWatch struct{}

func (ackWatch) Watch(_ *api.WatchRequest, stream api.Watch_WatchServer) error {
	if err := stream.Send(&api.WatchMessage{}); err != nil {
		return err
	}
	<-stream.Context().Done()
	return nil
}
func TestPrivateUnixControlSocketUsesSwarmKitTLS(t *testing.T) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(1), NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour), KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(grpc.Creds(credentials.NewTLS(&tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: key}}, MinVersion: tls.VersionTLS12})))
	api.RegisterWatchServer(server, ackWatch{})
	directory, err := os.MkdirTemp("", "l2w-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(directory)
	socket := filepath.Join(directory, "c.sock")
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	defer server.Stop()
	go func() { _ = server.Serve(listener) }()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	conn, err := dialLocal(ctx, socket)
	if err != nil {
		t.Fatal("TLS local control dial failed")
	}
	defer conn.Close()
	stream, err := api.NewWatchClient(conn).Watch(ctx, &api.WatchRequest{})
	if err != nil {
		t.Fatal(err)
	}
	ack, err := stream.Recv()
	if err != nil || ack == nil || len(ack.Events) != 0 {
		t.Fatal("TLS watch ACK failed")
	}
}
