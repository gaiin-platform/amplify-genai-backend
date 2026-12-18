import {getLogger} from "../common/logging.js";

const logger = getLogger("assistants.artifactStreamHandler");

// The model writes this when the artifact is finished. It must never reach the user.
export const ARTIFACT_COMPLETE_MARKER = "~END_A~";

/**
 * Looks for the completion marker in the text received so far (anywhere in it, not only at the start).
 *
 * Returns:
 *  - emit:     text that is safe to send to the client now
 *  - hold:     a trailing piece that could still turn into the marker once more text arrives
 *              (the longest suffix of `buffer` that is a proper prefix of the marker); keep it for the next call
 *  - complete: true when the whole marker was found. `emit` is then everything before it
 *              and anything after the marker is dropped.
 */
export const scanArtifactMarker = (buffer, marker = ARTIFACT_COMPLETE_MARKER) => {
    const markerIndex = buffer.indexOf(marker);
    if (markerIndex !== -1) {
        return {emit: buffer.slice(0, markerIndex), hold: "", complete: true};
    }

    // Longest suffix of the buffer that is a proper prefix of the marker. A "~" earlier in the text
    // (e.g. "~5 min") does not matter: it is flushed as soon as it cannot be the start of the marker.
    const maxHold = Math.min(buffer.length, marker.length - 1);
    for (let len = maxHold; len > 0; len--) {
        if (buffer.endsWith(marker.slice(0, len))) {
            return {emit: buffer.slice(0, buffer.length - len), hold: buffer.slice(buffer.length - len), complete: false};
        }
    }
    return {emit: buffer, hold: "", complete: false};
};

/**
 * Sits between the LLM stream and the client stream of one artifact generation round.
 * Passes content through, removes the completion marker and records that it was seen.
 */
export class ArtifactStreamHandler {
    constructor(originalStream) {
        this.originalStream = originalStream;
        this.llmResponse = "";
        this.buffer = ""; // text held back because it may be the start of the marker
        this.isComplete = false;
        this.lastChunkAt = Date.now();
    }

    transform(chunk) {
        // Final safeguard against undefined content
        if (chunk === undefined || chunk === null) {
            return "data: "+JSON.stringify({d: ""}) + '\n\n';
        }

        // Convert to string to handle any remaining edge cases
        const safeChunk = String(chunk);

        // Don't send literal "undefined" strings
        if (safeChunk === "undefined" || safeChunk === "null") {
            return "data: "+JSON.stringify({d: ""}) + '\n\n';
        }

        return "data: "+JSON.stringify({d: safeChunk}) + '\n\n';
    }

    write(chunk) {
        this.lastChunkAt = Date.now();
        // Stop processing chunks once artifact is complete
        if (this.isComplete) {
            return false;
        }

        // Fix format check - LiteLLM actually sends {"s":0,"d":"content"} not {"d":"content"}
        if (chunk.startsWith('data: {"s"')) {
            const jsonString = chunk.slice(6);
            try {
                const parsedData = JSON.parse(jsonString);
                const extractedChunk = parsedData.d; // Extract content from {"s":0,"d":"content"}

                // Don't add undefined to buffer to prevent frontend corruption
                if (extractedChunk === undefined || extractedChunk === null) {
                    return false;
                }

                this.llmResponse += extractedChunk;

                const {emit, hold, complete} = scanArtifactMarker(this.buffer + extractedChunk);
                this.buffer = hold;

                if (emit.length > 0) {
                    this.originalStream.write(this.transform(emit));
                }

                if (complete) {
                    this.isComplete = true;
                    logger.info("✅ ARTIFACT_COMPLETE_MARKER found! Artifact generation complete.");
                    return true;
                }

            } catch (error) {
                logger.debug("Error parsing chunk:", chunk, "continuing...");
            }

        } else {
            // allow meta data and other non-content to pass through
            this.originalStream.write(chunk);
        }

        return false;
    }

    // Call when the LLM stream has ended. Text held back as a possible marker start never became
    // the marker (e.g. the stream ended on "~END"), so it is ordinary text and must be sent.
    flush() {
        if (this.isComplete || this.buffer.length === 0) {
            return;
        }
        const pending = this.buffer;
        this.buffer = "";
        this.originalStream.write(this.transform(pending));
    }

    getAccumulatedResponse() {
        return this.llmResponse;
    }

    isArtifactComplete() {
        return this.isComplete;
    }
}
