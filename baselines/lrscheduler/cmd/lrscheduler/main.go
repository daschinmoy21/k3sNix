// Command lrscheduler is the upstream kube-scheduler with the LRScheduler
// Score plugin registered. Run it with --config config.yaml, which enables
// the plugin at weight W1 next to the default plugins, and
// LRSCHEDULER_REGISTRY set to the registry's host:port. With --config the
// scheduler ignores --kubeconfig: it runs as a pod with a ServiceAccount,
// like deploy/31-scheduler.yaml, or the config sets
// clientConnection.kubeconfig.
package main

import (
	"os"

	"k8s.io/component-base/cli"
	"k8s.io/kubernetes/cmd/kube-scheduler/app"

	"k3snix/baselines/lrscheduler"
)

func main() {
	os.Exit(cli.Run(app.NewSchedulerCommand(app.WithPlugin(lrscheduler.Name, lrscheduler.New))))
}
