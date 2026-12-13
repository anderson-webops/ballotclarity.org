const { EventEmitter } = require("node:events");
const { PassThrough, Readable, Writable } = require("node:stream");
const { buffer } = require("node:stream/consumers");
const engine = require("tar-engine");

function extract(options) {
	if (options.file) return engine.extract(options);
	const input = new PassThrough();
	const extraction = engine.extract({ ...options, input: input.iterator({ destroyOnReturn: false }) });
	const sink = new Writable({
		write(chunk, encoding, callback) { input.write(chunk, encoding, callback); },
		final(callback) { input.end(); extraction.then(() => callback(), callback); },
		destroy(error, callback) { input.destroy(); callback(error); }
	});
	extraction.then(() => input.resume(), error => sink.destroy(error));
	sink.once("finish", () => sink.emit("end"));
	return sink;
}

function create(options, files) {
	const stream = Readable.fromWeb(engine.create(options, files));
	stream.concat = () => buffer(stream);
	return stream;
}

function list(options) {
	const reader = new EventEmitter();
	reader.end = input => {
		try {
			for (const entry of engine.entriesSync(input, { strict: options.strict, onwarn: options.onwarn })) {
				const events = new EventEmitter();
				Object.assign(events, { path: entry.path, type: entry.type, size: entry.size, mode: entry.mode });
				events.concat = () => Buffer.from(entry.bytes());
				events.resume = () => {};
				if (options.filter && !options.filter(entry.path, events)) continue;
				options.onentry?.(events);
				if (events.listenerCount("data")) events.emit("data", events.concat());
				events.emit("end");
			}
		} catch (error) { reader.emit("error", error); }
	};
	return reader;
}

module.exports = { extract, x: extract, create, c: create, list, t: list };
