"""Video-only indexed Matroska projected over a bounded loopback Range reader.

Each two-second slot starts with a verified keyframe on the source clock. Cues
are fixed at open time. Encoding is lazy and storage does not scale with the
virtual file length. The original, audio and subtitles are handled by IINA.
"""
from collections import Counter, OrderedDict
from contextlib import closing, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import errno
import os
import re
import secrets
import select
import shutil
import socket
import struct
import subprocess
from threading import BoundedSemaphore, Lock, Thread
import time

from bridge_video_windows import read_cursor, write_json
from experiment2d_r3 import PerformanceLimit, SegmentRequestCancelled
from motion_admin import remove_session_cursor
from resource_budget import ResourceBusy
from frame_timeline import TIMELINE_REASONS, TimelineError

EBML = 0x1A45DFA3
SEGMENT = 0x18538067
INFO = 0x1549A966
TRACKS = 0x1654AE6B
CUES = 0x1C53BB6B
SEEK_HEAD = 0x114D9B74
CLUSTER = 0x1F43B675
STEP = 2
SLOT = 8 * 1024 * 1024
CHUNK = 64 * 1024
MIN_FREE = 512 * 1024 * 1024


class ReadCancelled(RuntimeError):
    pass


class UnavailablePiece(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def identifier(value):
    return value.to_bytes((value.bit_length()+7)//8,'big')


def ebml_size(value, width=None):
    if width is None:
        width=next(n for n in range(1,9) if value < (1<<(7*n))-1)
    if not 0<=value < (1<<(7*width))-1:
        raise ValueError('invalid EBML size')
    return ((1<<(7*width))|value).to_bytes(width,'big')


def element(tag, data):
    return identifier(tag)+ebml_size(len(data))+data


def uint(tag, n, width=None):
    return element(tag,n.to_bytes(width or max(1,(n.bit_length()+7)//8),'big'))


def children(data):
    def vint(offset, size_field):
        if offset >= len(data) or not data[offset]:
            raise ValueError('invalid EBML header')
        bits=data[offset].bit_length()-1
        width=8-bits
        if offset+width>len(data):
            raise ValueError('incomplete EBML header')
        number=int.from_bytes(data[offset:offset+width],'big')
        return ((number & ((1<<(7*width))-1)) if size_field else number,width)
    cursor=0
    while cursor < len(data):
        start=cursor
        tag,tagwidth=vint(cursor,False)
        cursor+=tagwidth
        size,width=vint(cursor,True)
        cursor+=width
        end=len(data) if size == (1<<(7*width))-1 else cursor+size
        if end>len(data):
            raise ValueError('incomplete EBML element')
        yield tag,bytes(data[cursor:end]),bytes(data[start:end])
        cursor=end


def open_segment(engine, index):
    # The TS cache can evict a file just before open. Once open, the file
    # descriptor remains readable even if a concurrent request evicts it.
    for _ in range(2):
        path = engine.process_segment(index, 'native_window')
        with engine.guard:
            try:
                return path.open('rb')
            except FileNotFoundError:
                pass
    raise RuntimeError('piece vanished during cache rotation')


def remux_piece(ffmpeg, source, index, frames):
    result=subprocess.run([ffmpeg,'-v','error','-nostdin','-copyts','-i','pipe:0',
        '-map','0:v:0','-c','copy','-avoid_negative_ts','disabled','-f','matroska','-live','1',
        '-cluster_time_limit','2000','-cluster_size_limit','8000000','pipe:1'],
        stdin=source,capture_output=True,check=True,timeout=8)
    root=list(children(result.stdout))
    if [tag for tag,_,_ in root] != [EBML,SEGMENT]:
        raise ValueError('unexpected Matroska envelope')
    movie=list(children(root[1][1]))
    tracks=next(data for tag,data,_ in movie if tag==TRACKS)
    track,=(item for item in children(tracks) if item[0]==0xAE)
    props={tag:payload for tag,payload,_ in children(track[1])}
    if (track[0]!=0xAE or props.get(0x83)!=b'\x01' or props.get(0xD7)!=b'\x01' or
            props.get(0x86)!=b'V_MPEG4/ISO/AVC' or not props.get(0x63A2)):
        raise ValueError('unexpected track type or codec')
    expected_duration=round(1_000_000_000/60)
    if abs(int.from_bytes(props.get(0x23E383,b''),'big')-expected_duration)>1:
        raise ValueError('unexpected frame duration')
    codec=(props[0x63A2],props[0xE0])
    clusters=[]
    observed=[]
    for tag,data,raw in movie:
        if tag!=CLUSTER:
            continue
        content=list(children(data))
        stamp=next(int.from_bytes(body,'big') for k,body,_ in content if k==0xE7)
        for key,body,_ in content:
            if key==0xA3:
                if len(body)<5 or body[0]!=0x81:
                    raise ValueError('unexpected SimpleBlock')
                pts=stamp+int.from_bytes(body[1:3],'big',signed=True)
                observed.append((pts,bool(body[3]&0x80)))
            elif key==0xA0:
                raise ValueError('unsupported Matroska BlockGroup')
        clusters.append(raw)
    start=index*STEP*1000
    if len(observed)!=frames or observed[0]!=(start,True):
        raise ValueError('piece length, clock or keyframe mismatch')
    if any(abs(pts-(start+round(i*1000/60)))>1 for i,(pts,_) in enumerate(observed)):
        raise ValueError('non-contiguous Matroska timestamp')
    info=next(data for tag,data,_ in movie if tag==INFO)
    if next(int.from_bytes(body,'big') for tag,body,_ in children(info) if tag==0x2AD7B1)!=1_000_000:
        raise ValueError('unexpected Matroska timestamp scale')
    return root[0][2],tracks,codec,b''.join(clusters)


def header(preamble,tracks,duration,count,slot=SLOT):
    info=element(INFO,uint(0x2AD7B1,1_000_000)+element(0x4489,struct.pack('>d',duration*1000))+
        element(0x4D80,b'IINA-Motion')+element(0x5741,b'IINA-Motion'))
    tracks=element(TRACKS,tracks)

    def seek_head(info_pos,track_pos,cue_pos):
        return element(SEEK_HEAD,b''.join(element(0x4DBB,element(0x53AB,identifier(tag))+
            uint(0x53AC,pos,8)) for tag,pos in ((INFO,info_pos),(TRACKS,track_pos),(CUES,cue_pos))))

    def cue_list(base):
        return element(CUES,b''.join(element(0xBB,uint(0xB3,idx*STEP*1000)+
            element(0xB7,uint(0xF7,1)+uint(0xF1,base+idx*slot,8))) for idx in range(count)))

    info_pos=len(seek_head(0,0,0))
    track_pos=info_pos+len(info)
    cue_pos=track_pos+len(tracks)
    base=cue_pos+len(cue_list(0))
    content=seek_head(info_pos,track_pos,cue_pos)+info+tracks+cue_list(base)
    assert len(content)==base
    return preamble+identifier(SEGMENT)+ebml_size(base+count*slot,8)+content


class Projection:
    def __init__(self,engine,token,metrics,max_cache=48*1024*1024):
        self.engine=engine
        self.resources=getattr(engine, 'resources', None)
        self.token=token
        self.path=f'/c/{token}/motion.mkv'
        self.metrics=metrics
        self.max_cache=max_cache
        self.lock=Lock()
        self.piece_locks=[Lock() for _ in range(engine.count)]
        self.cached=OrderedDict()
        self.total=0
        self.closed=False
        self.unavailable={}
        self.transient=OrderedDict()
        self.delivered=OrderedDict()
        self.epoch=-1
        p,t,self.codec,data=self.create(0)
        self.header=header(p,t,engine.duration,engine.count)
        self.length=len(self.header)+engine.count*SLOT
        self.remember(0,data)

    def create(self,index):
        if shutil.disk_usage(self.engine.root).free < MIN_FREE:
            raise UnavailablePiece('storage_low')
        duration=min(STEP,self.engine.duration-index*STEP)
        frames=round(duration*60)
        with open_segment(self.engine,index) as source, (
                self.engine.video_claim('indexed_mux') if self.resources else nullcontext()):
            result=remux_piece(self.engine.ffmpeg,source,index,frames)
        data=result[3]
        if len(data)>SLOT-9:
            raise UnavailablePiece('slot_capacity')
        return result

    def remember(self,index,data):
        if index in self.cached:
            return
        self.cached[index]=data
        self.total+=len(data)
        while self.total>self.max_cache:
            _,old=self.cached.popitem(last=False)
            self.total-=len(old)
        self.metrics('cache',size=self.total)
        if self.resources:
            self.resources.record_cache(self.total)

    def slot(self,index,cancelled=lambda: False,*,prefetch=False):
        piece_lock=self.piece_locks[index]
        while not piece_lock.acquire(timeout=.06):
            if self.closed or cancelled():
                raise ReadCancelled()
        try:
            if self.closed or cancelled():
                raise ReadCancelled()
            with self.lock:
                if index in self.cached:
                    self.cached.move_to_end(index)
                    self.metrics('prefetch_reuse' if prefetch else 'reuse',piece=index)
                    return self.cached[index]
                if index in self.unavailable:
                    self.metrics('suppressed',piece=index)
                    raise UnavailablePiece(self.unavailable[index])
                if time.monotonic() < self.transient.get(index,(0,''))[0]:
                    self.metrics('suppressed',piece=index)
                    raise UnavailablePiece(self.transient[index][1])
            self.metrics('prepare',piece=index)
            try:
                with self.engine.segment_request(cancelled):
                    _,_,codec,data=self.create(index)
                if codec!=self.codec:
                    raise UnavailablePiece('codec_change')
            except ResourceBusy as error:
                self.metrics('resource_deferrals',piece=index)
                raise UnavailablePiece(str(error)) from error
            except SegmentRequestCancelled as error:
                self.metrics('encode_cancelled',piece=index)
                raise ReadCancelled() from error
            except PerformanceLimit as error:
                with self.lock:
                    self.unavailable[index]=str(error)
                raise UnavailablePiece(str(error)) from error
            except (TimelineError, UnavailablePiece) as error:
                reason=str(error)
                if reason not in TIMELINE_REASONS | {'storage_low','slot_capacity','codec_change'}:
                    reason='render_error'
                with self.lock:
                    if reason in TIMELINE_REASONS | {'slot_capacity','codec_change'}:
                        self.unavailable[index]=reason
                    else:
                        self.cooldown(index,reason,4)
                self.metrics(reason,piece=index)
                raise UnavailablePiece(reason) from error
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:
                reason='storage_low' if getattr(error,'errno',None)==errno.ENOSPC else 'render_error'
                with self.lock:
                    self.cooldown(index,reason,4)
                self.metrics(reason,piece=index)
                raise UnavailablePiece(reason) from error
            self.metrics('ready',piece=index,size=len(data))
            with self.lock:
                self.remember(index,data)
            if cancelled():
                self.metrics('retained_after_cancel',piece=index)
                raise ReadCancelled()
            return data
        finally:
            piece_lock.release()

    def cooldown(self,index,reason,seconds):
        self.transient[index]=time.monotonic()+seconds,reason
        self.transient.move_to_end(index)
        while len(self.transient)>64:
            self.transient.popitem(last=False)

    def generation(self,epoch):
        with self.lock:
            if epoch > self.epoch:
                self.epoch=epoch
                self.delivered.clear()
                self.metrics('generation')

    def supplied(self,index,epoch):
        with self.lock:
            if epoch != self.epoch:
                return
            self.delivered[index]=None
            self.delivered.move_to_end(index)
            while len(self.delivered)>256:
                self.delivered.popitem(last=False)
            self.metrics('delivered',piece=index)

    def status(self,position,count):
        with self.lock:
            now=time.monotonic()
            relevant=range(max(0,position-2),min(self.engine.count,position+18))
            errors={i:self.unavailable[i] for i in relevant if i in self.unavailable}
            errors.update({i:reason for i,(until,reason) in self.transient.items()
                           if i in relevant and now<until})
            return {'epoch':self.epoch,'ready':list(self.cached),'sent':list(self.delivered),
                    'updated_ms':time.time_ns()//1_000_000,
                    'errors':errors,'count':count,'duration_s':self.engine.duration}

    def chunks(self,offset,end,cancelled=lambda: False,epoch=-1):
        while offset<end and not self.closed:
            if offset<len(self.header):
                stop=min(len(self.header),end)
                yield self.header[offset:stop]
                offset=stop
                continue
            index,inner=divmod(offset-len(self.header),SLOT)
            data=self.slot(index,cancelled)
            from_start=inner==0
            void=identifier(0xEC)+ebml_size(SLOT-len(data)-9,8)
            # Hold the read reference through response completion; eviction
            # can remove the cache's reference while this generator still owns it.
            with (self.resources.claim('indexed_read', len(data)) if self.resources else nullcontext()):
                yield from self.send_slot(data, void, offset, end, inner, index, epoch, from_start)
            offset += min(SLOT-inner, end-offset)

    def send_slot(self,data,void,offset,end,inner,index,epoch,from_start):
        while inner<SLOT and offset<end and not self.closed:
            step=min(CHUNK,end-offset,SLOT-inner)
            if inner<len(data):
                piece=data[inner:inner+step]
            elif inner<len(data)+len(void):
                start=inner-len(data)
                piece=void[start:start+step]
            else:
                piece=bytes(step)
            offset+=len(piece)
            inner+=len(piece)
            yield piece
            if from_start and inner>=len(data):
                self.supplied(index,epoch)
                from_start=False


class RangeHandler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_HEAD(self):
        self.serve(False)

    def do_GET(self):
        self.serve(True)

    def serve(self,body):
        projection=self.server.projection
        if self.path!=projection.path:
            self.send_error(404)
            return
        value=self.headers.get('Range')
        first,last=0,projection.length-1
        if value:
            match=re.fullmatch(r'bytes=(\d{1,16})-(\d{0,16})',value)
            if not match:
                self.range_error(projection.length)
                return
            first=int(match[1])
            last=min(last,int(match[2])) if match[2] else last
            if last<first:
                self.range_error(projection.length)
                return
        self.connection.settimeout(4)
        try:
            projection.metrics('range' if value else 'open')
            self.send_response(206 if value else 200)
            if value:
                self.send_header('Content-Range',f'bytes {first}-{last}/{projection.length}')
            self.send_header('Content-Type','video/x-matroska')
            self.send_header('Content-Length',str(last-first+1))
            self.send_header('Accept-Ranges','bytes')
            self.send_header('Connection','close')
            self.end_headers()
            if body:
                requested_epoch=projection.epoch
                with closing(projection.chunks(first,last+1,self.client_gone,requested_epoch)) as pieces:
                    for piece in pieces:
                        self.wfile.write(piece)
        except ReadCancelled:
            projection.metrics('request_cancelled')
        except UnavailablePiece:
            projection.metrics('unavailable_reads')
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            projection.metrics('connection_ended')

    def client_gone(self):
        try:
            if not select.select([self.connection],[],[],0)[0]:
                return False
            return self.connection.recv(1,socket.MSG_PEEK)==b''
        except OSError:
            return True

    def range_error(self,length):
        self.send_response(416)
        self.send_header('Content-Range',f'bytes */{length}')
        self.send_header('Content-Length','0')
        self.end_headers()


class RangeServer(ThreadingHTTPServer):
    daemon_threads=False

    def __init__(self,projection):
        self.projection=projection
        self.capacity=BoundedSemaphore(4)
        super().__init__(('127.0.0.1',0),RangeHandler)

    def process_request(self, request, client_address):
        if not self.capacity.acquire(blocking=False):
            try:
                request.settimeout(.15)
                request.sendall(b'HTTP/1.0 503 Busy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            self.projection.metrics('busy_connections')
            return
        try:
            super().process_request(request,client_address)
        except Exception:
            self.capacity.release()
            raise

    def process_request_thread(self,request,address):
        try:
            super().process_request_thread(request,address)
        finally:
            self.capacity.release()


def serve_indexed(engine,ready_path,stop_path,cursor_path,max_wall,position,duration):
    counters=Counter()
    statistics=Lock()
    status_path=ready_path.with_name('indexed-status.json')
    result_path=ready_path.with_name('indexed-result.json')
    started=last_contact=time.monotonic()
    current_index=int(position/STEP)
    last_read=[None]
    closed=False

    def record(kind,**fields):
        with statistics:
            if kind=='cache':
                counters['peak_cache_bytes']=max(counters['peak_cache_bytes'],fields['size'])
            else:
                counters[kind]+=1

    def snapshot():
        with statistics:
            return dict(counters)

    projection=Projection(engine,secrets.token_hex(16),record)

    def stopped():
        return closed or engine.stop.is_set() or stop_path.is_file()

    def prewarm():
        while not stopped():
            cursor=last_read[0]
            if cursor is None or cursor['paused'] or cursor['seeking']:
                time.sleep(.08)
                continue
            epoch=cursor['epoch']
            index=int(cursor['position']/STEP)
            # Waiting-for-original sessions prepare the currently useful runway.
            # While active, a separate worker only prepares beyond a known gap.
            if cursor.get('active') is True:
                with projection.lock:
                    gaps=[i for i in range(index,min(index+5,engine.count)) if i in projection.unavailable]
                if not gaps:
                    time.sleep(.14)
                    continue
                index=max(gaps)+1
            def stale():
                latest=last_read[0]
                return (stopped() or latest is None or latest['epoch']!=epoch or
                        latest['seeking'] or latest['paused'])
            for slot in range(index,min(index+5,engine.count)):
                if stale():
                    record('prefetch_superseded')
                    break
                with projection.lock:
                    if slot in projection.cached or slot in projection.unavailable:
                        continue
                try:
                    projection.slot(slot,stale,prefetch=True)
                except ReadCancelled:
                    record('prefetch_superseded')
                    break
                except UnavailablePiece:
                    continue
            time.sleep(.18)

    for slot in range(1,min(3,engine.count)):
        if stopped():
            return
        try:
            projection.slot(slot,stopped)
        except UnavailablePiece:
            pass
    with RangeServer(projection) as server:
        serving=Thread(target=server.serve_forever,kwargs={'poll_interval':.1})
        warmer=Thread(target=prewarm,name='motion-indexed-prewarm')
        serving.start()
        warmer.start()
        try:
            write_json(status_path,projection.status(current_index,snapshot()))
            write_json(ready_path,{'ready':True,'presentation':'indexed_track','pid':os.getpid(),
                                   'version':'2W.4','duration_s':engine.duration,
                                   'source_duration_s':duration,
                                   'url':f'http://127.0.0.1:{server.server_port}'+projection.path})
            last_contact=time.monotonic()
            contacted=False
            while not stopped() and time.monotonic()-started<max_wall:
                cursor=read_cursor(cursor_path,engine.duration)
                last_read[0]=cursor
                if cursor is not None:
                    contacted=True
                    last_contact=time.monotonic()
                    current_index=int(cursor['position']/STEP)
                    projection.generation(cursor['epoch'])
                if time.monotonic()-last_contact>(18 if contacted else 45):
                    record('contact_timeout')
                    break
                status = projection.status(current_index,snapshot())
                if projection.resources and cursor is not None and cursor.get('active'):
                    edge = current_index
                    sent = set(status['sent'])
                    while edge in sent:
                        edge += 1
                    projection.resources.record_runway(edge*STEP-cursor['position'])
                if projection.resources:
                    status['resource_budget'] = projection.resources.snapshot()
                write_json(status_path,status)
                time.sleep(.09)
        finally:
            closed=True
            projection.closed=True
            ready_path.unlink(missing_ok=True)
            engine.close()
            server.shutdown()
            serving.join()
            warmer.join()
            cursor=read_cursor(cursor_path,engine.duration) or last_read[0]
            result_state='finished' if cursor and cursor.get('completed') is True else 'stopped'
            if projection.resources:
                projection.cached.clear()
                projection.resources.record_cache(0)
            write_json(result_path,{'state':result_state,'count':snapshot(),
                         'resource_budget':projection.resources.snapshot() if projection.resources else {}})
            remove_session_cursor(ready_path, cursor_path)
            status_path.unlink(missing_ok=True)
