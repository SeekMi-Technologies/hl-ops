// Read-only local Swarm watch. Never emits objects, environment or RPC error text.
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"regexp"
	"sync"
	"time"

	"github.com/gogo/protobuf/proto"
	"github.com/moby/swarmkit/v2/api"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
)

type record struct {
	version  uint64
	terminal bool
}
type evidence struct {
	mu          sync.Mutex
	version     uint64
	bad         string
	tasks       map[string]record
	service     string
	initialized bool
}

func terminal(t *api.Task) bool {
	if t.Status.State < api.TaskStateAssigned && t.DesiredState == api.TaskStateRemove {
		return true
	}
	switch t.Status.State {
	case api.TaskStateCompleted, api.TaskStateShutdown, api.TaskStateFailed, api.TaskStateRejected, api.TaskStateRemove:
		return true
	}
	return false
}

func (e *evidence) noteTask(t *api.Task, version uint64, removed bool) {
	if t == nil || t.ServiceID != e.service {
		e.bad = "unexpected_task"
		return
	}
	if t.Status.State == api.TaskStateOrphaned {
		e.bad = "orphaned_task"
	}
	if removed && !terminal(t) {
		e.bad = "unconfirmed_removal"
	}
	if old, ok := e.tasks[t.ID]; !ok || version >= old.version {
		e.tasks[t.ID] = record{version, terminal(t) && t.DesiredState != api.TaskStateRunning}
	}
	if len(e.tasks) > 10000 {
		e.bad = "observer_limit"
	}
}

func allocatorOnly(old, current *api.Node) bool {
	if old == nil || current == nil || old.ID != current.ID {
		return false
	}
	copy := proto.Clone(old).(*api.Node)
	copy.Meta.Version = current.Meta.Version
	copy.Meta.UpdatedAt = current.Meta.UpdatedAt
	copy.Attachments = current.Attachments
	return proto.Equal(copy, current)
}

func (e *evidence) apply(msg *api.WatchMessage) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if msg == nil || len(msg.Events) == 0 {
		e.bad = "invalid_stream_version"
		return
	}
	for _, event := range msg.Events {
		if event.Object == nil {
			e.bad = "missing_object"
			continue
		}
		if task := event.Object.GetTask(); task != nil {
			e.noteTask(task, task.Meta.Version.Index, event.Action == api.WatchActionKindRemove)
		} else if node := event.Object.GetNode(); node != nil {
			if event.Action != api.WatchActionKindUpdate || event.OldObject == nil ||
				!allocatorOnly(event.OldObject.GetNode(), node) {
				e.bad = "node_change"
			}
		} else if service := event.Object.GetService(); service != nil {
			if service.ID != e.service || event.Action != api.WatchActionKindUpdate || service.Meta.Version.Index == 0 {
				e.bad = "service_change"
			} else if service.Meta.Version.Index > e.version {
				e.version = service.Meta.Version.Index
			}
		} else {
			e.bad = "unexpected_object"
		}
	}
}

func (e *evidence) status(floor uint64) (bool, string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.bad != "" {
		return false, e.bad
	}
	if !e.initialized || e.version < floor {
		return false, ""
	}
	for _, task := range e.tasks {
		if !task.terminal {
			return false, ""
		}
	}
	return true, ""
}

type request struct {
	Command string `json:"command"`
	Version uint64 `json:"version"`
}
type response struct {
	OK      bool   `json:"ok"`
	Ready   bool   `json:"ready,omitempty"`
	Stopped bool   `json:"stopped,omitempty"`
	Error   string `json:"error,omitempty"`
}

func snapshot(ctx context.Context, client api.ControlClient, e *evidence) response {
	tasks, err := client.ListTasks(ctx, &api.ListTasksRequest{Filters: &api.ListTasksRequest_Filters{ServiceIDs: []string{e.service}}})
	if err != nil {
		return response{Error: "snapshot_unavailable"}
	}
	nodes, err := client.ListNodes(ctx, &api.ListNodesRequest{})
	if err != nil || len(nodes.Nodes) == 0 {
		return response{Error: "snapshot_unavailable"}
	}
	service, err := client.GetService(ctx, &api.GetServiceRequest{ServiceID: e.service})
	if err != nil || service.Service == nil || service.Service.Spec.Annotations.Name != "larry2_core" {
		return response{Error: "wrong_service"}
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, task := range tasks.Tasks {
		e.noteTask(task, task.Meta.Version.Index, false)
	}
	if e.bad != "" {
		return response{Error: e.bad}
	}
	e.initialized = true
	return response{OK: true}
}

func awaitFence(ctx context.Context, e *evidence, floor uint64) response {
	// Event-only: snapshots were completed BEFORE the Python zero-spec CAS.
	// Receiving its Service.Meta.Version drains all earlier task/node batches.
	for {
		ready, failure := e.status(floor)
		if failure != "" {
			return response{Error: failure}
		}
		if ready {
			return response{OK: true, Stopped: true}
		}
		select {
		case <-ctx.Done():
			return response{OK: true}
		case <-time.After(20 * time.Millisecond):
		}
	}
}

func dialLocal(ctx context.Context, socket string) (*grpc.ClientConn, error) {
	// SwarmKit node.initManagerConnection uses TLS on its private Unix socket.
	// Trust comes from the root-owned socket bind and exact service identity,
	// matching the daemon client without reading manager certificates.
	return grpc.DialContext(ctx, "passthrough:///local-control",
		grpc.WithTransportCredentials(credentials.NewTLS(&tls.Config{InsecureSkipVerify: true, MinVersion: tls.VersionTLS12})),
		grpc.WithBlock(), grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		}))
}

func observe(socket, serviceID string) error {
	if !regexp.MustCompile(`^[a-z0-9]{20,32}$`).MatchString(serviceID) {
		return errors.New("invalid service")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Minute)
	defer cancel()
	dialCtx, dialCancel := context.WithTimeout(ctx, 10*time.Second)
	defer dialCancel()
	conn, err := dialLocal(dialCtx, socket)
	if err != nil {
		return errors.New("dial_unavailable")
	}
	defer conn.Close()
	mask := api.WatchActionKindCreate | api.WatchActionKindUpdate | api.WatchActionKindRemove
	stream, err := api.NewWatchClient(conn).Watch(ctx, &api.WatchRequest{
		Entries: []*api.WatchRequest_WatchEntry{
			{Kind: "task", Action: mask, Filters: []*api.SelectBy{{By: &api.SelectBy_ServiceID{ServiceID: serviceID}}}},
			{Kind: "node", Action: mask},
			{Kind: "service", Action: mask, Filters: []*api.SelectBy{{By: &api.SelectBy_ID{ID: serviceID}}}},
		}, IncludeOldObject: true,
	})
	if err != nil {
		return errors.New("watch_unavailable")
	}
	ack, err := stream.Recv()
	if err != nil || ack == nil || len(ack.Events) != 0 || ack.Version != nil {
		return errors.New("ack_unavailable")
	}
	e := &evidence{tasks: map[string]record{}, service: serviceID}
	go func() {
		for {
			message, err := stream.Recv()
			if err != nil {
				e.mu.Lock()
				e.bad = "stream_lost"
				e.mu.Unlock()
				return
			}
			e.apply(message)
		}
	}()
	encoder := json.NewEncoder(os.Stdout)
	if err := encoder.Encode(response{OK: true, Ready: true}); err != nil {
		return err
	}
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 1024), 4096)
	for scanner.Scan() {
		var req request
		if json.Unmarshal(scanner.Bytes(), &req) != nil || (req.Command != "snapshot" && req.Command != "stopped") {
			return errors.New("invalid request")
		}
		queryCtx, queryCancel := context.WithTimeout(ctx, 8*time.Second)
		var result response
		if req.Command == "snapshot" {
			result = snapshot(queryCtx, api.NewControlClient(conn), e)
		} else {
			result = awaitFence(queryCtx, e, req.Version)
		}
		queryCancel()
		if err := encoder.Encode(result); err != nil {
			return err
		}
	}
	return scanner.Err()
}

func main() {
	failure := "observer_unavailable"
	if len(os.Args) == 3 {
		if err := observe(os.Args[1], os.Args[2]); err == nil {
			return
		} else {
			switch err.Error() {
			case "dial_unavailable", "watch_unavailable", "ack_unavailable":
				failure = err.Error()
			}
		}
	}
	_ = json.NewEncoder(os.Stdout).Encode(response{Error: failure})
	fmt.Fprintln(os.Stderr, "observer unavailable")
	os.Exit(1)
}
