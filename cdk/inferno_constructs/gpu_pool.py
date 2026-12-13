"""Phase 6: the "smart" model pool on GPU (created only with -c gpu_enabled=true).

  internal ALB :8080 listener
    default action          -> fast pool (Fargate, CPU, the professor's tier)
    rule priority 10:
      X-Model-Pool: smart   -> THIS pool's target group
                                 ECS service on an ECS Managed Instances capacity
                                 provider (AWS-managed EC2 GPU instances: patched,
                                 drained and replaced by ECS), one GPU per task

Why Managed Instances (not Fargate, not a self-managed ASG): Fargate has no
GPUs. An ASG capacity provider would make us own the AMI (GPU drivers),
patching and draining. Managed Instances picks instances from our
instance_requirements (exactly gpu_instance_type), ships the NVIDIA driver
and container toolkit, and scales instances with the tasks.

L2 construct: aws-cdk-lib (2.279) has ecs.ManagedInstancesCapacityProvider,
so no L1 (CfnCapacityProvider) is needed. The service is an
ecs.FargateService with a capacity provider strategy (the pattern the CDK
docs give for Managed Instances; the task definition is MANAGED_INSTANCES).

The model: the same ModelFetcher init container as the CPU tier, with
model_key_smart; the GGUF goes to a task volume on the instance's managed
storage (gpu_storage_gib). The GPU container waits for it (SUCCESS).
Health grace (gpu_health_grace_s) is longer than the CPU tier's: a 9B or 35B
GGUF from S3 plus loading into VRAM takes minutes (Scenario E, cold start).
"""

from aws_cdk import (
    Duration,
    Size,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_elasticloadbalancingv2 as elbv2,
    aws_logs as logs,
    aws_s3 as s3,
)
from constructs import Construct

POOL_HEADER = "X-Model-Pool"
RULE_PRIORITY = 10


class GpuPool(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        cluster: ecs.Cluster,
        listener: elbv2.ApplicationListener,
        model_bucket: s3.IBucket,
        model_key: str,
        server_image: ecs.ContainerImage,
        fetcher_image: ecs.ContainerImage,
        instance_type: str,
        instance_vcpus: int,
        instance_memory_gib: int,
        capacity: str,
        storage_gib: int,
        slots: str,
        ctx: str,
        threads: str,
        gpu_layers: str,
        desired_count: int,
        health_grace_s: int,
    ) -> None:
        super().__init__(scope, construct_id)

        self.security_group = ec2.SecurityGroup(
            self, "Sg", vpc=vpc, description="GPU inference (smart pool)", allow_all_outbound=True
        )
        self.capacity_provider = ecs.ManagedInstancesCapacityProvider(
            self,
            "Capacity",
            subnets=vpc.private_subnets,
            security_groups=[self.security_group],
            capacity_option_type=(ecs.CapacityOptionType.SPOT if capacity == "spot"
                                  else ecs.CapacityOptionType.ON_DEMAND),
            task_volume_storage=Size.gibibytes(storage_gib),
            instance_requirements=ec2.InstanceRequirementsConfig(
                # Exactly the SPEC instance type; the minimums restate it so a
                # typo in the allowed list cannot silently pick something smaller.
                allowed_instance_types=[instance_type],
                v_cpu_count_min=instance_vcpus,
                memory_min=Size.gibibytes(instance_memory_gib),
                accelerator_count_min=1,
                # ECS rejects a non-zero accelerator count without accelerator
                # types (CreateCapacityProvider 400; cdk synth cannot see it).
                accelerator_types=[ec2.AcceleratorType.GPU],
                accelerator_manufacturers=[ec2.AcceleratorManufacturer.NVIDIA],
            ),
        )
        cluster.add_managed_instances_capacity_provider(self.capacity_provider)

        # One task per instance: leave room for the ECS agent and the OS.
        task_cpu = instance_vcpus * 1024 - 256
        task_memory = instance_memory_gib * 1024 - 2048
        self.task_definition = ecs.TaskDefinition(
            self,
            "Task",
            compatibility=ecs.Compatibility.MANAGED_INSTANCES,
            network_mode=ecs.NetworkMode.AWS_VPC,
            cpu=str(task_cpu),
            memory_mib=str(task_memory),
        )
        self.task_definition.add_volume(name="models")
        model_bucket.grant_read(self.task_definition.task_role)

        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_WEEK)
        fetcher = self.task_definition.add_container(
            "ModelFetcher",
            image=fetcher_image,
            essential=False,
            memory_reservation_mib=512,
            environment={
                "MODEL_BUCKET": model_bucket.bucket_name,
                "MODEL_KEY": model_key,
                "MODEL_PATH": "/models/model.gguf",
            },
            logging=ecs.LogDrivers.aws_logs(stream_prefix="fetcher-gpu", log_group=log_group),
        )
        fetcher.add_mount_points(ecs.MountPoint(container_path="/models", source_volume="models", read_only=False))

        server = self.task_definition.add_container(
            "InferenceGpu",
            image=server_image,
            essential=True,
            gpu_count=1,
            memory_reservation_mib=task_memory - 1024,
            environment={
                "MODEL_PATH": "/models/model.gguf",
                "LLAMA_PARALLEL": slots,
                "LLAMA_CTX": ctx,
                "LLAMA_THREADS": threads,
                "LLAMA_N_GPU_LAYERS": gpu_layers,
                "LLAMA_PORT": "8080",
            },
            port_mappings=[ecs.PortMapping(container_port=8080)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="inference-gpu", log_group=log_group),
        )
        server.add_mount_points(ecs.MountPoint(container_path="/models", source_volume="models", read_only=True))
        server.add_container_dependencies(
            ecs.ContainerDependency(container=fetcher, condition=ecs.ContainerDependencyCondition.SUCCESS)
        )

        self.service = ecs.FargateService(
            self,
            "Service",
            cluster=cluster,
            task_definition=self.task_definition,
            desired_count=desired_count,
            security_groups=[self.security_group],
            enable_execute_command=True,
            min_healthy_percent=0,  # one GPU instance: replace, do not double up during deploys
            health_check_grace_period=Duration.seconds(health_grace_s),
            capacity_provider_strategies=[
                ecs.CapacityProviderStrategy(
                    capacity_provider=self.capacity_provider.capacity_provider_name, weight=1)
            ],
        )

        self.target_group = listener.add_targets(
            "SmartTargets",
            priority=RULE_PRIORITY,
            conditions=[elbv2.ListenerCondition.http_header(POOL_HEADER, ["smart"])],
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[self.service.load_balancer_target(container_name="InferenceGpu", container_port=8080)],
            health_check=elbv2.HealthCheck(
                path="/health",  # llama-server 503 while the model loads into VRAM
                interval=Duration.seconds(15),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
            deregistration_delay=Duration.seconds(30),
        )
