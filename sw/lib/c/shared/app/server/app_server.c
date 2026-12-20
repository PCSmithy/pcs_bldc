/* Includes */
#include "app_server.h"
#include "app_server_trace.h"

#include <string.h>

#include "FreeRTOS.h"
#include "task.h"

#include "ringbuf.h"
#include "lib_protobuf.h"
#include "lib_build_config.h"   // project build-identity seam (LIB_BUILD_IDENTITY)

/* Defines */

// Log capture bound (fw~obs_log_001).
#define APP_SERVER_LOG_BUF_BYTES (512U)

// Longest text chunk per LogText message: the schema field minus its NUL.
#define APP_SERVER_LOG_CHUNK_CHARS (sizeof(((shared_LogText *) 0)->text) - 1U)

// Transmit headroom a full LogText frame needs; the drain holds off (bytes
// stay ring-buffered) rather than popping text a full transport would drop.
#define APP_SERVER_LOG_WIRE_RESERVE ((uint32_t) IO_COBSFRAME_WIRE_MAX(APP_SERVER_LOG_CHUNK_CHARS + 16U))

// Bound on the disconnect-edge RX flush of a dead session's queued bytes.
#define APP_SERVER_RX_DRAIN_MAX_BYTES (4096U)

// Bound on the envelope bytes a Samples message costs beyond its data: the
// head and tail maxima below (a few bytes over the encoded size). The
// framing rest of fw~conn_trace_005's W is IO_COBSFRAME_WIRE_MAX's own.
#define APP_SERVER_SAMPLES_ENVELOPE_OVERHEAD (APP_SERVER_SAMPLES_HEAD_MAX + APP_SERVER_SAMPLES_TAIL_MAX)

// A Samples message is hand-encoded around the run of records popped straight
// into the frame payload (fw~conn_trace_005), in nanopb's field order:
// first_cycle, data, period_cycles, count. The envelope key and length and
// the fields before the data need at most HEAD_MAX bytes ahead of the data;
// the fields after it at most TAIL_MAX behind.
#define APP_SERVER_SAMPLES_HEAD_MAX  (2U + 2U + 1U + 5U + 1U + 2U)
#define APP_SERVER_SAMPLES_TAIL_MAX  (1U + 5U + 1U + 5U)
#define APP_SERVER_SAMPLES_DATA_MAX  (sizeof(((trace_Samples *) 0)->data.bytes))

// Link-throughput-test bounds (fw~conn_server_005). The payload cap is the
// schema's; the frame cap keeps a runaway request finite.
#define APP_SERVER_LINK_TEST_MAX_PAYLOAD (sizeof(((shared_LinkTestFrame *) 0)->payload.bytes))
#define APP_SERVER_LINK_TEST_MAX_FRAMES  (1000000U)

// Transmit capacity the streams leave unused, so a reply always has a frame's
// worth of room in the pass it is produced (fw~conn_server_001).
#define APP_SERVER_REPLY_WIRE_RESERVE ((uint32_t) IO_COBSFRAME_WIRE_MAX(LIB_PROTOBUF_ENVELOPE_MAX))

// A pass's frames stage here and reach the transport as one write, so a pass
// costs one transfer rather than one per frame (fw~conn_server_006). Sized
// past what the link budget lets a millisecond carry; a backlog pass that
// outgrows it takes a second write, never less capacity.
#define APP_SERVER_TX_STAGE_BYTES (768U)

/* Private Data Definitions */

// An accepted EnterBootloaderRequest: its reply still to leave, then counting
// passes to the entry.
typedef enum
{
    APP_SERVER_BOOTLOADER_IDLE = 0U,
    APP_SERVER_BOOTLOADER_REPLYING,
    APP_SERVER_BOOTLOADER_COUNTING,
} app_server_bootloader_E;

typedef struct
{
    const app_server_config_S * config;
    bool wasConnected;
    uint32_t telemetryDivider;
    ringbuf_t logRing;
    uint8_t logStorage[APP_SERVER_LOG_BUF_BYTES];
    // Link throughput test; remaining == 0 means no test is running, so the
    // count reaching zero is what frees the service for the next request.
    uint32_t linkTestRemaining;
    uint32_t linkTestSeq;
    uint32_t linkTestPayloadBytes;
    app_server_bootloader_E bootloaderState;
    uint32_t bootloaderTicks;
    // RX sized to the frame cap (callback-decoded watches don't count toward
    // the encode bound); TX to the largest envelope the board encodes, plus the
    // header reserve lib_protobuf_encodeEnvelope stages the payload behind.
    uint8_t rxFrame[IO_COBSFRAME_MAX_PAYLOAD];
    uint8_t txBytes[LIB_PROTOBUF_ENVELOPE_MAX + LIB_PROTOBUF_ENVELOPE_HEADER_MAX];
    uint8_t txStage[APP_SERVER_TX_STAGE_BYTES];
    size_t  txStageLen;
    // A reply the transport could not take yet; retried before any new request.
    uint8_t pendingReply[LIB_PROTOBUF_ENVELOPE_MAX];
    size_t  pendingReplyLen;
    // Two envelopes are live at once during dispatch, and each is far too
    // large for the 2 KB server-task stack.
    shared_Envelope rxEnvelope;
    shared_Envelope txEnvelope;
} app_server_data_S;

static app_server_data_S app_server_data;
static app_server_data_S * const data = &app_server_data;

// A Samples run lands in txBytes behind room for the message head, with the
// tail after it: the buffer holds the worst case or the build breaks.
_Static_assert(sizeof(((app_server_data_S *) 0)->txBytes) >=
                   (APP_SERVER_SAMPLES_HEAD_MAX + APP_SERVER_SAMPLES_DATA_MAX + APP_SERVER_SAMPLES_TAIL_MAX),
               "txBytes cannot hold the worst-case Samples frame");

// The mid-pass retry places a frame into an emptied stage, so the stage holds
// the largest frame the frame driver can produce.
_Static_assert(APP_SERVER_TX_STAGE_BYTES >= IO_COBSFRAME_WIRE_MAX(IO_COBSFRAME_MAX_PAYLOAD),
               "the transmit stage cannot hold one max-size frame");

/* Private Function Definitions */

static void app_server_private_zeroEnvelope(shared_Envelope * const env)
{
    (void) memset(env, 0, sizeof(*env));
}

// Transmit capacity left for this pass: what the transport can take beyond
// the frames already staged.
static uint32_t app_server_private_txFree(void)
{
    const uint32_t transport = IO_serial_txFree(data->config->serial);
    return (transport > data->txStageLen) ? (transport - (uint32_t) data->txStageLen) : 0U;
}

// [impl->fw~conn_server_006~1] the pass's staged frames leave as one write.
static void app_server_private_flushStage(void)
{
    if (data->txStageLen > 0U)
    {
        IO_serial_write(data->config->serial, data->txStage, (uint32_t) data->txStageLen);
        data->txStageLen = 0U;
    }
}

// [impl->fw~conn_server_006~1] frame payload onto the pass's stage: whole
// frames only, false when the transport has no room for it. A frame the
// transport can take but the stage cannot flushes the stage first.
// [impl->fw~conn_proto_004~1] accepted frames leave in order; one that does
// not fit the remaining capacity is reported dropped.
static bool app_server_private_stageFrame(const uint8_t * const payload, size_t len)
{
    bool staged = false;
    const uint32_t transportRoom = app_server_private_txFree();
    if (transportRoom > 0U)
    {
        const uint32_t stageRoom = APP_SERVER_TX_STAGE_BYTES - (uint32_t) data->txStageLen;
        uint32_t room = (stageRoom < transportRoom) ? stageRoom : transportRoom;
        size_t wireLen = 0U;
        staged = IO_COBSFrame_encode(data->config->frame, payload, len,
                                     &data->txStage[data->txStageLen], room, &wireLen);
        if (!staged && (stageRoom < transportRoom) && (data->txStageLen > 0U))
        {
            app_server_private_flushStage();
            room = (APP_SERVER_TX_STAGE_BYTES < transportRoom) ? APP_SERVER_TX_STAGE_BYTES : transportRoom;
            staged = IO_COBSFrame_encode(data->config->frame, payload, len, data->txStage, room, &wireLen);
        }
        if (staged)
        {
            data->txStageLen += wireLen;
        }
    }
    return staged;
}

static bool app_server_private_sendEnvelope(const shared_Envelope * const env)
{
    bool sent = false;
    size_t encodedLen = 0U;
    if (lib_protobuf_encode(shared_Envelope_fields, env, data->txBytes, sizeof(data->txBytes), &encodedLen))
    {
        sent = app_server_private_stageFrame(data->txBytes, encodedLen);
    }
    return sent;
}

// [impl->fw~conn_trace_005~1] one Samples per message: the group's period, its
// first record's cycle index, the record count, and the concatenated data.
// The data already sits at txBytes[HEAD_MAX ..); the fields go around it and
// the frame starts wherever the header ends up, so nothing is moved.
static bool app_server_private_sendSamplesRun(uint32_t periodCycles, uint32_t firstCycle,
                                              uint32_t count, size_t dataLen)
{
    uint8_t * const dataStart = &data->txBytes[APP_SERVER_SAMPLES_HEAD_MAX];

    // Every field is written, zero or not: a proto3 reader takes an absent
    // field and a present zero alike, so only the bytes differ from nanopb's.
    uint8_t * tail = &dataStart[dataLen];
    *tail = (uint8_t) ((uint32_t) trace_Samples_period_cycles_tag << 3U);
    tail++;
    tail += lib_protobuf_varint(periodCycles, tail);
    *tail = (uint8_t) ((uint32_t) trace_Samples_count_tag << 3U);
    tail++;
    tail += lib_protobuf_varint(count, tail);
    const size_t tailLen = (size_t) (tail - &dataStart[dataLen]);

    uint8_t fields[APP_SERVER_SAMPLES_HEAD_MAX];
    size_t fieldsLen = 0U;
    fields[fieldsLen] = (uint8_t) ((uint32_t) trace_Samples_first_cycle_tag << 3U);
    fieldsLen++;
    fieldsLen += lib_protobuf_varint(firstCycle, &fields[fieldsLen]);
    fields[fieldsLen] = (uint8_t) (((uint32_t) trace_Samples_data_tag << 3U) | 2U);
    fieldsLen++;
    fieldsLen += lib_protobuf_varint((uint32_t) dataLen, &fields[fieldsLen]);
    const size_t messageLen = fieldsLen + dataLen + tailLen;

    uint8_t envelope[APP_SERVER_SAMPLES_HEAD_MAX];
    size_t envelopeLen = 0U;
    envelopeLen += lib_protobuf_varint(((uint32_t) shared_Envelope_samples_tag << 3U) | 2U, &envelope[envelopeLen]);
    envelopeLen += lib_protobuf_varint((uint32_t) messageLen, &envelope[envelopeLen]);

    uint8_t * const frame = dataStart - (envelopeLen + fieldsLen);
    (void) memcpy(frame, envelope, envelopeLen);
    (void) memcpy(&frame[envelopeLen], fields, fieldsLen);
    return app_server_private_stageFrame(frame, envelopeLen + fieldsLen + dataLen + tailLen);
}

// Transmit capacity available to the streams: whatever exceeds the reply reserve.
static uint32_t app_server_private_streamTxFree(void)
{
    const uint32_t txFree = app_server_private_txFree();
    return (txFree > APP_SERVER_REPLY_WIRE_RESERVE) ? (txFree - APP_SERVER_REPLY_WIRE_RESERVE) : 0U;
}

// [impl->fw~conn_server_001~1] a reply the transport cannot take now is held
// and retried ahead of the next request, so no request goes unanswered.
static bool app_server_private_flushPendingReply(void)
{
    if (data->pendingReplyLen > 0U)
    {
        if (app_server_private_stageFrame(data->pendingReply, data->pendingReplyLen))
        {
            data->pendingReplyLen = 0U;
        }
    }
    return (data->pendingReplyLen == 0U);
}

static void app_server_private_sendReply(const shared_Envelope * const reply)
{
    size_t encodedLen = 0U;
    if (lib_protobuf_encode(shared_Envelope_fields, reply, data->txBytes, sizeof(data->txBytes), &encodedLen))
    {
        if (!app_server_private_stageFrame(data->txBytes, encodedLen))
        {
            (void) memcpy(data->pendingReply, data->txBytes, encodedLen);
            data->pendingReplyLen = encodedLen;
        }
    }
}

// [impl->fw~conn_server_005~1] admission: bounds, then exclusivity.
static bool app_server_private_admitLinkTest(const shared_LinkTestRequest * const request,
                                             shared_Response * const response)
{
    bool accepted = false;
    if ((request->payload_bytes < 1U) || (request->payload_bytes > APP_SERVER_LINK_TEST_MAX_PAYLOAD))
    {
        (void) strcpy(response->cause, "payload_bytes out of range");
    }
    else if ((request->frame_count < 1U) || (request->frame_count > APP_SERVER_LINK_TEST_MAX_FRAMES))
    {
        (void) strcpy(response->cause, "frame_count out of range");
    }
    else if (data->linkTestRemaining > 0U)
    {
        (void) strcpy(response->cause, "link test already running");
    }
    else
    {
        data->linkTestSeq = 0U;
        data->linkTestPayloadBytes = request->payload_bytes;
        data->linkTestRemaining = request->frame_count;
        accepted = true;
    }
    response->accepted = accepted;
    return accepted;
}

// [impl->fw~conn_server_009~1] admission: a board with an entry, no entry
// already on its way, then the board's verdict.
static void app_server_private_admitBootloader(shared_Response * const response)
{
    const app_server_config_S * const config = data->config;
    if ((config->bootloaderEntryAllowed == NULL) || (config->enterBootloader == NULL))
    {
        (void) strcpy(response->cause, "unsupported request");
    }
    else if (data->bootloaderState != APP_SERVER_BOOTLOADER_IDLE)
    {
        (void) strcpy(response->cause, "bootloader entry pending");
    }
    else if (config->bootloaderEntryAllowed(response))
    {
        response->accepted = true;
        data->bootloaderState = APP_SERVER_BOOTLOADER_REPLYING;
    }
    else
    {
        response->accepted = false;
    }
}

// [impl->fw~conn_server_009~1] the count starts on the pass that writes the
// reply and runs with or without a host; the board's verdict is taken again
// at its end, and an entry it refuses is dropped.
static void app_server_private_runBootloader(void)
{
    if ((data->bootloaderState == APP_SERVER_BOOTLOADER_REPLYING) && (data->pendingReplyLen == 0U))
    {
        data->bootloaderState = APP_SERVER_BOOTLOADER_COUNTING;
        data->bootloaderTicks = 0U;
    }
    else if (data->bootloaderState == APP_SERVER_BOOTLOADER_COUNTING)
    {
        data->bootloaderTicks++;
        if (data->bootloaderTicks >= APP_SERVER_BOOTLOADER_DELAY_TICKS)
        {
            data->bootloaderState = APP_SERVER_BOOTLOADER_IDLE;
            shared_Response verdict = shared_Response_init_zero;
            if (data->config->bootloaderEntryAllowed(&verdict))
            {
                data->config->enterBootloader();
            }
        }
    }
    else
    {
        // No entry on its way, or its reply is still held.
    }
}

// [impl->fw~conn_server_001~1]
// [impl->fw~obs_identity_002~1]
static void app_server_private_handleEnvelope(const shared_Envelope * const request)
{
    shared_Envelope * const reply = &data->txEnvelope;
    app_server_private_zeroEnvelope(reply);
    reply->request_id = request->request_id;

    switch (request->which_payload)
    {
        case shared_Envelope_ping_tag:
            reply->which_payload = shared_Envelope_response_tag;
            reply->payload.response.accepted = true;
            break;

        case shared_Envelope_identity_request_tag:
            reply->which_payload = shared_Envelope_identity_tag;
            // Serve the named identity object, so wire and image report the
            // same bytes (and the anchor is always linked).
            (void) strcpy(reply->payload.identity.build_id, lib_build_identityString);
            break;

        // [impl->fw~conn_server_005~1]
        case shared_Envelope_link_test_request_tag:
            reply->which_payload = shared_Envelope_response_tag;
            (void) app_server_private_admitLinkTest(&request->payload.link_test_request,
                                                    &reply->payload.response);
            break;

        case shared_Envelope_enter_bootloader_request_tag:
            reply->which_payload = shared_Envelope_response_tag;
            app_server_private_admitBootloader(&reply->payload.response);
            break;

        case shared_Envelope_board_request_tag:
        {
            // The board hook owns the answer, a Reply result or a Response
            // verdict; without one, every board command is rejected.
            board_Reply result = board_Reply_init_zero;
            shared_Response verdict = shared_Response_init_zero;
            if (data->config->handleRequest == NULL)
            {
                (void) strcpy(verdict.cause, "unsupported request");
            }
            if ((data->config->handleRequest != NULL) &&
                data->config->handleRequest(&request->payload.board_request, &result, &verdict))
            {
                reply->which_payload = shared_Envelope_board_reply_tag;
                reply->payload.board_reply = result;
            }
            else
            {
                reply->which_payload = shared_Envelope_response_tag;
                reply->payload.response = verdict;
            }
            break;
        }

        // [impl->fw~conn_trace_006~1] accepted watch lists answer with the
        // capability report; rejections fall back to the Response verdict.
        case shared_Envelope_watch_request_tag:
        {
            trace_TraceStatus status = trace_TraceStatus_init_zero;
            shared_Response verdict = shared_Response_init_zero;
            if (app_server_trace_admit(&status, &verdict))
            {
                reply->which_payload = shared_Envelope_trace_status_tag;
                reply->payload.trace_status = status;
            }
            else
            {
                reply->which_payload = shared_Envelope_response_tag;
                reply->payload.response = verdict;
            }
            break;
        }

        // [impl->fw~conn_trace_006~1]
        case shared_Envelope_trace_status_request_tag:
            reply->which_payload = shared_Envelope_trace_status_tag;
            app_server_trace_status(&reply->payload.trace_status);
            break;

        case shared_Envelope_read_request_tag:
        {
            trace_ReadReply readReply = trace_ReadReply_init_zero;
            shared_Response verdict = shared_Response_init_zero;
            if (app_server_trace_read(&request->payload.read_request, &readReply, &verdict))
            {
                reply->which_payload = shared_Envelope_read_reply_tag;
                reply->payload.read_reply = readReply;
            }
            else
            {
                reply->which_payload = shared_Envelope_response_tag;
                reply->payload.response = verdict;
            }
            break;
        }

        case shared_Envelope_write_request_tag:
            reply->which_payload = shared_Envelope_response_tag;
            reply->payload.response.accepted =
                app_server_trace_write(&request->payload.write_request, &reply->payload.response);
            break;

        default:
            reply->which_payload = shared_Envelope_response_tag;
            reply->payload.response.accepted = false;
            (void) strcpy(reply->payload.response.cause, "unsupported request");
            break;
    }

    app_server_private_sendReply(reply);
}

// Envelope-level submsg_callback hook: nanopb wipes the payload union before
// the chosen arm decodes, so the callbacks inside an arm are armed here.
static bool app_server_private_envelopeCallback(pb_istream_t * stream, const pb_field_t * field, void ** arg)
{
    bool ret = true;
    if (field->tag == shared_Envelope_board_request_tag)
    {
        board_Request * const request = (board_Request *) field->pData;
        request->cb_command.funcs.decode = (data->config != NULL) ? data->config->prepareCommand : NULL;   // NULL: the arm decodes plain
        request->cb_command.arg = NULL;
    }
    else
    {
        ret = app_server_trace_envelopeCallback(stream, field, arg);
    }
    return ret;
}

// [impl->fw~conn_server_001~1] a frame with no readable request_id is answered
// with that id 0.
static void app_server_private_rejectUnread(const char * const cause)
{
    shared_Envelope * const reply = &data->txEnvelope;
    app_server_private_zeroEnvelope(reply);
    reply->which_payload = shared_Envelope_response_tag;
    reply->payload.response.accepted = false;
    (void) strcpy(reply->payload.response.cause, cause);
    app_server_private_sendReply(reply);
}

static void app_server_private_pumpRequests(void)
{
    IO_COBSFrame_run();
    size_t frameLen = 0U;
    // A held reply stops the pump: the next request stays framed until the
    // reply ahead of it has left, so no request loses its answer.
    while (data->pendingReplyLen == 0U)
    {
        const IO_COBSFrame_receive_E received =
            IO_COBSFrame_receive(data->config->frame, data->rxFrame, sizeof(data->rxFrame), &frameLen);
        if (received == IO_COBSFRAME_RECEIVE_NONE)
        {
            break;
        }
        if (received == IO_COBSFRAME_RECEIVE_OVERSIZE)
        {
            app_server_private_rejectUnread("frame too large");
        }
        else
        {
            shared_Envelope * const request = &data->rxEnvelope;
            app_server_private_zeroEnvelope(request);
            // nanopb memsets the payload oneof before its arm decodes, so the
            // callbacks inside it are armed through the envelope-level hook.
            request->cb_payload.funcs.decode = app_server_private_envelopeCallback;
            if (lib_protobuf_decode(shared_Envelope_fields, data->rxFrame, frameLen, request))
            {
                app_server_private_handleEnvelope(request);
            }
            else
            {
                app_server_private_rejectUnread("decode error");
            }
        }
        IO_COBSFrame_run();
    }
}

// [impl->fw~obs_status_001~1]
static void app_server_private_publishTelemetry(void)
{
    shared_Envelope * const env = &data->txEnvelope;
    app_server_private_zeroEnvelope(env);
    env->which_payload = shared_Envelope_telemetry_tag;
    // Staged out of the stream's capacity, so a telemetry frame never eats the
    // reply reserve; a period with no room for a whole envelope frame is skipped.
    if ((data->config->buildTelemetry != NULL) &&
        (app_server_private_streamTxFree() >= APP_SERVER_REPLY_WIRE_RESERVE) &&
        data->config->buildTelemetry(&env->payload.telemetry))
    {
        (void) app_server_private_sendEnvelope(env);
    }
}

// [impl->fw~conn_trace_009~1] each group's buffered records leave in capture
// order, consecutive records of one group sharing a message
// [impl->fw~conn_trace_005~1] one Samples per message: the group's period, its
// first record's cycle index, the record count, and the concatenated data
static void app_server_private_drainSamples(void)
{
    // One pass spends only the transmit capacity present at its start and
    // takes only the records buffered at its start: what the transport frees
    // or the sampler adds meanwhile waits for the next pass. That bounds the
    // pass however fast the ring refills, and keeps a message a pass-worth of
    // records rather than the few that landed during the previous send.
    uint32_t budget = app_server_private_streamTxFree();
    uint32_t buffered = app_server_trace_bufferedBytes();
    bool progressing = true;
    while (progressing)
    {
        progressing = false;
        // A message starts only where a full one fits. A short message costs
        // the transport the same round as a full one, so fragments sent under
        // backpressure pin the link at their size and it never recovers;
        // records held back instead leave whole once capacity returns.
        const uint32_t fullWire = (uint32_t) IO_COBSFRAME_WIRE_MAX(
            APP_SERVER_SAMPLES_DATA_MAX + APP_SERVER_SAMPLES_ENVELOPE_OVERHEAD);
        if (budget >= fullWire)
        {
            uint32_t group = 0U;
            uint32_t cycle = 0U;
            size_t used = 0U;
            const uint32_t count = app_server_trace_popRun(&data->txBytes[APP_SERVER_SAMPLES_HEAD_MAX],
                                                           APP_SERVER_SAMPLES_DATA_MAX,
                                                           &buffered, &group, &cycle, &used);
            if (count > 0U)
            {
                // The records are already popped: a failed send drops them and
                // ends the pass, the host reading the loss as a cycle-index gap.
                const bool sent = app_server_private_sendSamplesRun(
                    app_server_trace_groupPeriodCycles(group), cycle, count, used);
                const uint32_t wire = (uint32_t) IO_COBSFRAME_WIRE_MAX(
                    used + APP_SERVER_SAMPLES_ENVELOPE_OVERHEAD);
                budget -= (wire < budget) ? wire : budget;
                progressing = sent;
            }
        }
    }
}

// [impl->fw~obs_log_002~1]
static void app_server_private_drainLog(void)
{
    if ((ringbuf_count(&data->logRing) > 0U) &&
        (app_server_private_streamTxFree() >= APP_SERVER_LOG_WIRE_RESERVE))
    {
        shared_Envelope * const env = &data->txEnvelope;
        app_server_private_zeroEnvelope(env);
        env->which_payload = shared_Envelope_log_tag;
        char * const text = env->payload.log.text;

        size_t chars = 0U;
        uint8_t byte = 0U;
        taskENTER_CRITICAL();
        while ((chars < APP_SERVER_LOG_CHUNK_CHARS) && (ringbuf_pop(&data->logRing, &byte)))
        {
            text[chars] = (char) byte;
            chars++;
        }
        taskEXIT_CRITICAL();
        text[chars] = '\0';

        (void) app_server_private_sendEnvelope(env);
    }
}

// [impl->fw~conn_server_005~1] last drain of the pass, measuring only the room
// the real services leave. The stage takes whole frames or none, so a short
// pass stops mid-count and resumes next pass.
static void app_server_private_drainLinkTest(void)
{
    bool sent = true;
    shared_Envelope * const env = &data->txEnvelope;
    if (data->linkTestRemaining > 0U)
    {
        // Only seq and payload change per frame, so the envelope is zeroed once
        // rather than once per frame of the throughput it measures.
        app_server_private_zeroEnvelope(env);
        env->which_payload = shared_Envelope_link_test_frame_tag;
    }
    while ((data->linkTestRemaining > 0U) && sent)
    {
        env->payload.link_test_frame.seq = data->linkTestSeq;
        env->payload.link_test_frame.payload.size = (pb_size_t) data->linkTestPayloadBytes;
        for (uint32_t i = 0U; i < data->linkTestPayloadBytes; i++)
        {
            env->payload.link_test_frame.payload.bytes[i] = (uint8_t) ((data->linkTestSeq + i) & 0xFFU);
        }

        // Whole frames only, and never into the reply reserve.
        const uint32_t reserve = (uint32_t) IO_COBSFRAME_WIRE_MAX(data->linkTestPayloadBytes + 16U);
        sent = (app_server_private_streamTxFree() >= reserve) && app_server_private_sendEnvelope(env);
        if (sent)
        {
            data->linkTestSeq++;
            data->linkTestRemaining--;
        }
    }
}

/* Public Function Definitions */

bool app_server_init(const app_server_config_S * const config)
{
    bool success = false;
    if ((config != NULL) &&
        (config->frame < IO_COBSFRAME_CHANNEL_COUNT) &&
        (config->serial < IO_SERIAL_CHANNEL_COUNT) &&
        (app_server_trace_init(config)))
    {
        data->config = config;
        data->wasConnected = false;
        data->telemetryDivider = 0U;
        data->linkTestRemaining = 0U;
        data->bootloaderState = APP_SERVER_BOOTLOADER_IDLE;
        ringbuf_init(&data->logRing, data->logStorage, sizeof(data->logStorage));
        success = true;
    }
    return success;
}

// [impl->fw~obs_status_001~1]
void app_server_run1ms(void)
{
    if (data->config != NULL)
    {
        // Everything gates on an open host connection — including the request
        // pump; the pre-configuration CDC read path is unsafe (see HW_USB.c).
        const bool connected = IO_serial_isConnected(data->config->serial);
        if (connected)
        {
            if (app_server_private_flushPendingReply())
            {
                app_server_private_pumpRequests();
            }

            data->telemetryDivider++;
            if (data->telemetryDivider >= APP_SERVER_TELEMETRY_PERIOD_TICKS)
            {
                data->telemetryDivider = 0U;
                app_server_private_publishTelemetry();
            }
            app_server_private_drainLog();
            app_server_private_drainSamples();
            app_server_private_drainLinkTest();
            app_server_private_flushStage();
        }
        else if (data->wasConnected)
        {
            // [impl->fw~conn_trace_003~1] the watch list dies with the port —
            // and so does any half-received or held frame from that session.
            // [impl->fw~conn_server_005~1] a link test is abandoned with it.
            app_server_trace_clear();
            if (data->bootloaderState == APP_SERVER_BOOTLOADER_REPLYING)
            {
                // The reply died with the session, and its entry with it.
                data->bootloaderState = APP_SERVER_BOOTLOADER_IDLE;
            }
            data->pendingReplyLen = 0U;
            data->linkTestRemaining = 0U;
            IO_COBSFrame_reset(data->config->frame);
            uint8_t discard[16];
            uint32_t drained = 0U;
            while ((IO_serial_read(data->config->serial, discard, sizeof(discard)) > 0U) &&
                   (drained < APP_SERVER_RX_DRAIN_MAX_BYTES))
            {
                drained += (uint32_t) sizeof(discard);
            }
        }
        else
        {
            // Disconnected steady state: nothing to serve.
        }
        data->wasConnected = connected;
        app_server_private_runBootloader();
    }
}

// [impl->fw~conn_trace_004~1]
void app_server_sampleCycle(void)
{
    app_server_trace_sampleCycle();
}

// [impl->fw~obs_log_001~1]
void app_server_logByte(uint8_t byte)
{
    if (data->config != NULL)
    {
        taskENTER_CRITICAL();
        if (!ringbuf_push(&data->logRing, byte))
        {
            uint8_t discarded = 0U;
            (void) ringbuf_pop(&data->logRing, &discarded);
            (void) ringbuf_push(&data->logRing, byte);
        }
        taskEXIT_CRITICAL();
    }
}
