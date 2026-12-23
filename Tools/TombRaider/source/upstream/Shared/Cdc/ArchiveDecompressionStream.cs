using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;

namespace TrRebootTools.Shared.Cdc
{
    public class ArchiveDecompressionStream : Stream
    {
        private const int Magic = 0x4D524443;

        private readonly bool _leaveOpen;
        private readonly bool _streaming;

        private readonly List<Chunk> _chunks = [];
        private long _position;
        private readonly long _length;

        private int _currentChunkIndex;
        private Stream? _currentChunkStream;
        private int _remainingChunkSize;

        public static bool IsCompressed(Stream archivePartStream, ArchiveBlobDescriptor blobRef)
        {
            archivePartStream.Position = blobRef.Offset;
            Span<byte> magic = stackalloc byte[4];
            archivePartStream.Read(magic);
            return BitConverter.ToInt32(magic) == Magic;
        }

        /// <param name="streaming">Inflate only what is read, instead of whole chunks. Nothing else may use the archive part stream meanwhile.</param>
        public ArchiveDecompressionStream(Stream archivePartStream, ArchiveBlobDescriptor blobDesc, bool leaveOpen, bool streaming = false)
        {
            _streaming = streaming;
            ArchivePartStream = archivePartStream;
            BlobDescriptor = blobDesc;
            _leaveOpen = leaveOpen;

            ArchivePartStream.Position = blobDesc.Offset;
            BinaryReader reader = new(archivePartStream);
            int magic = reader.ReadInt32();
            if (magic != Magic)
                throw new InvalidDataException();

            int type = reader.ReadInt32();
            int numChunks = reader.ReadInt32();
            reader.ReadInt32();

            long chunkOffset = archivePartStream.Position + 8 * numChunks;
            chunkOffset = (chunkOffset + 0xF) & ~0xF;

            for (int i = 0; i < numChunks; i++)
            {
                int uncompressedSize = reader.ReadInt32() >> 8;
                int compressedSize = reader.ReadInt32();
                _chunks.Add(new Chunk(chunkOffset, uncompressedSize, compressedSize));

                chunkOffset += compressedSize;
                chunkOffset = (chunkOffset + 0xF) & ~0xF;

                _length += uncompressedSize;
            }

            _currentChunkIndex = -1;
        }

        public Stream ArchivePartStream
        {
            get;
        }

        public ArchiveBlobDescriptor BlobDescriptor
        {
            get;
        }

        public override int Read(byte[] buffer, int offset, int count)
        {
            if (_remainingChunkSize == 0)
                NextChunk();

            int totalReadSize = 0;
            while (count > 0 && _currentChunkStream != null)
            {
                int chunkReadSize = Math.Min(count, _remainingChunkSize);
                _currentChunkStream.ReadAtLeast(buffer.AsSpan(offset, chunkReadSize), chunkReadSize, false);
                offset += chunkReadSize;
                count -= chunkReadSize;
                totalReadSize += chunkReadSize;

                _remainingChunkSize -= chunkReadSize;
                if (_remainingChunkSize == 0)
                    NextChunk();
            }
            _position += totalReadSize;
            return totalReadSize;
        }

        public override long Length => _length;

        public override long Position
        {
            get => _position;
            set => throw new NotSupportedException();
        }

        private void NextChunk()
        {
            if (_currentChunkIndex == _chunks.Count)
                return;

            if (_currentChunkStream != null && _currentChunkStream != ArchivePartStream)
                _currentChunkStream.Dispose();

            _currentChunkStream = null;

            _currentChunkIndex++;
            if (_currentChunkIndex == _chunks.Count)
            {
                _remainingChunkSize = 0;
                return;
            }

            Chunk chunk = _chunks[_currentChunkIndex];
            ArchivePartStream.Position = chunk.Offset;
            _remainingChunkSize = chunk.UncompressedSize;
            if (chunk.CompressedSize == chunk.UncompressedSize)
            {
                _currentChunkStream = ArchivePartStream;
            }
            else
            {
                ArchivePartStream.Position += 2;
                if (_streaming)
                {
                    _currentChunkStream = new DeflateStream(ArchivePartStream, CompressionMode.Decompress, true);
                    return;
                }
                using Stream decompressStream = new DeflateStream(ArchivePartStream, CompressionMode.Decompress, true);
                byte[] data = new BinaryReader(decompressStream).ReadBytes(chunk.UncompressedSize);
                _currentChunkStream = new MemoryStream(data);
            }
        }

        private readonly record struct Chunk(long Offset, int UncompressedSize, int CompressedSize);

        public override long Seek(long offset, SeekOrigin origin)
        {
            throw new NotSupportedException();
        }

        public override void SetLength(long value)
        {
            throw new NotSupportedException();
        }

        public override void Write(byte[] buffer, int offset, int count)
        {
            throw new NotSupportedException();
        }

        public override void Flush()
        {
        }

        public override bool CanRead => true;

        public override bool CanSeek => false;

        public override bool CanWrite => false;

        protected override void Dispose(bool disposing)
        {
            base.Dispose(disposing);

            if (_currentChunkStream != null && _currentChunkStream != ArchivePartStream)
                _currentChunkStream?.Dispose();

            if (!_leaveOpen)
                ArchivePartStream.Dispose();
        }
    }
}
