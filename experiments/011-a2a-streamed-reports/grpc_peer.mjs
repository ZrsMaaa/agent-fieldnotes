import { randomUUID } from 'node:crypto';
import { promisify } from 'node:util';
import {
  AgentCard, GetTaskRequest, SendMessageRequest, StreamResponse, Task,
  TaskArtifactUpdateEvent, TaskStatusUpdateEvent,
} from '@a2a-js/sdk';
import { ClientFactory } from '@a2a-js/sdk/client';
import { GrpcTransportFactory } from '@a2a-js/sdk/client/grpc';
import { AgentEvent, DefaultRequestHandler, InMemoryTaskStore } from '@a2a-js/sdk/server';
import { A2AService, grpcService, UserBuilder } from '@a2a-js/sdk/server/grpc';
import { Server, ServerCredentials } from '@grpc/grpc-js';

function expenseCard(address) {
  return AgentCard.fromJSON({
    name: 'Expense reporter',
    description: 'Streams one receipt per artifact update.',
    version: '1',
    capabilities: { streaming: true },
    defaultInputModes: ['text/plain'],
    defaultOutputModes: ['text/plain'],
    skills: [{
      id: 'expenses', name: 'Expenses', description: 'Send the expense report.', tags: ['expenses'],
    }],
    supportedInterfaces: [{ protocolVersion: '1.0', protocolBinding: 'GRPC', url: address }],
  });
}

async function read(address) {
  const factory = new ClientFactory({ transports: [new GrpcTransportFactory()] });
  const client = await factory.createFromAgentCard(expenseCard(address));
  const request = SendMessageRequest.fromJSON({
    message: {
      messageId: randomUUID(), role: 'ROLE_USER', parts: [{ text: 'Send the expense report.' }],
    },
  });
  const events = [];
  for await (const response of client.sendMessageStream(request, { signal: AbortSignal.timeout(10_000) })) {
    events.push(StreamResponse.toJSON(response));
  }
  const id = events[0]?.task?.id;
  if (!id) throw new Error('Expected a task ID in the initial streaming response.');
  const task = await client.getTask(GetTaskRequest.fromJSON({ id }), { signal: AbortSignal.timeout(5_000) });
  console.log(JSON.stringify({ events, task: Task.toJSON(task) }));
}

async function serve(reports) {
  const executor = {
    async execute({ taskId, contextId, userMessage }, bus) {
      const name = userMessage.parts[0]?.content?.value;
      const rows = reports[name];
      if (!Array.isArray(rows)) throw new Error(`Unknown expense report: ${name}`);

      bus.publish(AgentEvent.task(Task.fromJSON({
        id: taskId, contextId, status: { state: 'TASK_STATE_SUBMITTED' },
      })));
      for (const [index, [receiptId, cents]] of rows.entries()) {
        bus.publish(AgentEvent.artifactUpdate(TaskArtifactUpdateEvent.fromJSON({
          taskId, contextId,
          append: index > 0,
          lastChunk: index === rows.length - 1,
          artifact: {
            artifactId: 'expenses',
            parts: [{ text: String(cents), metadata: { receipt_id: receiptId } }],
          },
        })));
      }
      bus.publish(AgentEvent.statusUpdate(TaskStatusUpdateEvent.fromJSON({
        taskId, contextId, status: { state: 'TASK_STATE_COMPLETED' },
      })));
    },
    async cancelTask() {},
  };
  const listenAddress = '127.0.0.1:0';
  const card = expenseCard(listenAddress);
  const requestHandler = new DefaultRequestHandler(card, new InMemoryTaskStore(), executor);
  const server = new Server();
  server.addService(A2AService, grpcService({ requestHandler, userBuilder: UserBuilder.noAuthentication }));
  const bind = promisify(server.bindAsync.bind(server));
  const port = await bind(listenAddress, ServerCredentials.createInsecure());
  const address = `127.0.0.1:${port}`;
  card.supportedInterfaces[0].url = address;
  process.stdin.once('end', () => server.forceShutdown());
  process.stdin.resume();
  console.log(JSON.stringify({ address }));
}

const [mode, argument] = process.argv.slice(2);
if (mode === 'read' && argument) {
  await read(argument);
} else if (mode === 'serve' && argument) {
  await serve(JSON.parse(argument));
} else {
  throw new Error('Usage: node grpc_peer.mjs read <host:port> | serve <reports-json>');
}
