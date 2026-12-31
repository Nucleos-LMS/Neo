#!/usr/bin/perl
# Make and use the keys that sign Neo's desktop updates. Run this on your own
# Mac, never on the Neo server:
#
#   perl neo_update_key.pl create               makes the two keys, once
#   perl neo_update_key.pl sign manifest.json   shows an update list, then signs it
#                                               (or several: each is shown and
#                                               confirmed, one password for all)
#   perl neo_update_key.pl sign --spare ...     the same with the spare key
#
# Needs only what macOS brings: Perl and the ssh tools. (Its openssl cannot be
# relied on for this kind of key.) ssh-keygen makes the keys and asks for their
# passwords; a private ssh-agent, stopped again right away, signs. This script
# never reads a private key or a password, and never uses the network.
use strict;
use warnings;
use Digest::SHA qw(sha256_hex);
use Errno qw(EPERM EACCES);
use Fcntl qw(O_WRONLY O_CREAT O_EXCL);
use File::Temp qw(tempdir);
use IO::Socket::UNIX;
use JSON::PP ();
use MIME::Base64 qw(encode_base64 decode_base64);

my ($KEYGEN, $AGENT, $ADD) = map { "/usr/bin/$_" } qw(ssh-keygen ssh-agent ssh-add);
my $DIR = "$ENV{HOME}/.neo-update-keys";
my %KEY = (current => ["$DIR/current", "$DIR/update_pubkey.pem"],
           spare   => ["$DIR/spare",   "$DIR/update_pubkey_spare.pem"]);
my $PREFIX = pack('H*', '302a300506032b6570032100');    # how an ed25519 public key file starts
my $agent_pid;

$| = 1;
umask 077;
$ENV{SSH_ASKPASS_REQUIRE} = 'never';                    # ask in this window
delete @ENV{qw(SSH_ASKPASS SSH_AUTH_SOCK)};
$SIG{$_} = sub { exit 130 } for qw(INT TERM HUP);
END { my $rc = $?; stop_agent(); $? = $rc }

sub fail { print STDERR "\nStopped: $_[0]\n"; exit 1 }

# macOS can keep Terminal out of Downloads, Desktop and Documents. All it says
# then is "Operation not permitted".
sub why {
    my $e = $!;
    return "$e" unless $e == EPERM || $e == EACCES;
    return "$e. If this is a Mac: open System Settings > Privacy & Security > Files & Folders, "
        . 'let Terminal use that folder, then quit and reopen Terminal';
}

sub stop_agent {
    return unless $agent_pid;
    kill 'TERM', $agent_pid;
    waitpid $agent_pid, 0;
    undef $agent_pid;
}

sub quietly {    # run a command, hide what it prints, say whether it worked
    my $pid = fork() // fail('could not start a program');
    if (!$pid) {
        open STDOUT, '>', '/dev/null';
        open STDERR, '>', '/dev/null';
        exec { $_[0] } @_ or POSIX::_exit(127);
    }
    waitpid $pid, 0;
    return $? == 0;
}

sub slurp {
    my ($path) = @_;
    open my $f, '<:raw', $path or fail("cannot read $path: " . why());
    local $/;
    my $s = <$f>;
    close $f;
    return $s // '';
}

sub write_new {
    my ($path, $text) = @_;
    sysopen(my $f, $path, O_WRONLY | O_CREAT | O_EXCL, 0644) or fail("cannot write $path: " . why());
    print $f $text or fail("cannot write $path: $!");
    close $f or fail("cannot write $path: $!");
}

# The 32 public bytes from an ssh "….pub" file, and the same as ssh sends them.
sub public_half {
    my ($file) = @_;
    my ($kind, $b64) = split ' ', slurp("$file.pub");
    my $blob = decode_base64($b64 // '');
    fail("$file.pub is not an ed25519 key")
        unless ($kind // '') eq 'ssh-ed25519' && length $blob == 51
        && substr($blob, 0, 19) eq pack('N/a* N', 'ssh-ed25519', 32);
    return (substr($blob, 19), $blob);
}

sub fingerprint { return substr(sha256_hex($_[0]), 0, 16) }

# ------------------------------------------------------------------ create

sub create {
    fail("$DIR already exists. Your keys are never overwritten. If you really want new ones, "
        . 'move that folder somewhere safe first.') if -e $DIR || -l $DIR;
    mkdir $DIR, 0700 or fail("cannot make $DIR: $!");
    print <<"T";
This makes two keys: the current one, and a spare in case the first is lost.
You will choose a password for each. Use two different, long passwords and save
both in your password manager. Nobody can recover them.
T
    for my $which (qw(current spare)) {
        my ($file, $pem) = @{ $KEY{$which} };
        print "\nPassword for the $which key (typed twice, nothing is shown):\n";
        system { $KEYGEN } $KEYGEN, '-q', '-t', 'ed25519', '-a', '100', '-C', "neo-update-$which",
            '-f', $file;
        my $made = $? == 0 && -f $file;
        # A key without a password opens with an empty one.
        my $open = $made && quietly($KEYGEN, '-y', '-P', '', '-f', $file);
        if (!$made || $open) {
            unlink map { ($_->[0], "$_->[0].pub", $_->[1]) } values %KEY;
            rmdir $DIR;
            fail($open ? 'a key needs a password. Nothing was kept, please start again.'
                       : 'no key was made. Nothing was kept, please start again.');
        }
        my ($raw) = public_half($file);
        write_new($pem, "-----BEGIN PUBLIC KEY-----\n" . encode_base64($PREFIX . $raw)
            . "-----END PUBLIC KEY-----\n");
        printf "Made the %s key. Its public fingerprint: %s\n", $which, fingerprint($raw);
    }
    print <<"T";

DONE. Now do these two things:

1. BACK UP, today. Copy the whole folder to a USB stick, for example:
     cp -R "$DIR" /Volumes/NAME-OF-YOUR-STICK/neo-update-keys
   Keep the stick away from this Mac. If both keys are ever lost, no installed
   app can update itself again and everyone must download Neo by hand.

2. SEND ONLY THESE TWO FILES to Neo. They are public, not secret:
     $KEY{current}[1]
     $KEY{spare}[1]
   To see them in the Finder:  open "$DIR"

Never send, upload or paste the files named "current" and "spare".
T
}

# -------------------------------------------------------------------- sign

# Read one update list, refuse anything odd, print what it says.
sub show {
    my ($path, $raw, $our) = @_;
    my $m = eval { JSON::PP->new->utf8->decode($raw) };
    fail("$path is not an update list") unless ref $m eq 'HASH' && ref $m->{files} eq 'HASH';
    my $ver = $m->{version} // '';
    fail("$path has no plain version number") if ref $ver || $ver !~ /\A\d+(?:\.\d+){1,3}\z/a;
    my $files = $m->{files};
    # Names are checked before they are shown: a list could hold characters
    # that make this window show something else.
    for my $n (sort keys %$files) {
        my $e = $files->{$n};
        fail("$path lists a file with an odd name or entry")
            unless $n =~ /\A(?:Neo|Echo)-[A-Za-z0-9._-]+\.(?:tgz|zip|exe)\z/a && ref $e eq 'HASH'
            && ($e->{sha256} // '') =~ /\A[0-9a-f]{64}\z/a && ($e->{size} // '') =~ /\A\d+\z/a;
    }
    fail("$path lists no files") unless %$files;
    for my $s (qw(mac win)) {
        my @todo = ($m->{$s} // {});
        while (defined(my $h = shift @todo)) {
            fail("$path is not an update list") unless ref $h eq 'HASH';
            for my $k (keys %$h) {
                my $v = $h->{$k};
                if (ref $v) { push @todo, $v; next }
                if ($k eq 'version') {
                    fail("$path names two different versions") if ($v // '') ne $ver;
                    next;
                }
                my ($n) = ($v // '') =~ m{\A/static/desktop/([^/]+)\z};
                fail("$path sends apps to a file it does not list")
                    unless defined $n && $files->{$n};
            }
        }
    }
    my %mine;    # only for a label below: a damaged file here must not stop the other key
    for my $k (values %KEY) {
        open my $f, '<', "$k->[0].pub" or next;
        my $blob = decode_base64((split ' ', <$f> // '')[1] // '');
        $mine{ substr($blob, 19) } = 1 if length $blob == 51;
    }
    my $keys = $m->{update_keys};
    fail("$path does not name this key, so the apps would refuse the signature. "
        . 'If the other key is meant, use it (--spare).')
        unless ref $keys eq 'ARRAY' && grep { !ref && defined && $_ eq encode_base64($our, '') } @$keys;
    print "\nUPDATE LIST  $path\n  version      $ver\n  fingerprint  ", sha256_hex($raw), "\n  files\n";
    printf "    %s  %s (%.1f MB)\n", $files->{$_}{sha256}, $_, $files->{$_}{size} / 1e6
        for sort keys %$files;
    # The apps will trust these keys from then on: a stranger's must stand out.
    print "  update keys built into these apps\n";
    for my $k (@$keys) {
        my $r = decode_base64($k);
        fail("$path names something that is not an update key")
            unless length $r == 32 && encode_base64($r, '') eq $k;
        print '    ', fingerprint($r), $r eq $our ? "  (the key you are signing with)\n"
            : $mine{$r} ? "  (your other key)\n" : "  NOT ONE OF YOUR KEYS ON THIS MAC\n";
    }
    return $ver;
}

sub start_agent {
    # Not $TMPDIR: a socket's path must stay short.
    my $sock = tempdir('neo-sign.XXXXXXXX', DIR => '/tmp', CLEANUP => 1) . '/agent';
    $agent_pid = fork() // fail('could not start ssh-agent');
    if (!$agent_pid) {
        open STDOUT, '>', '/dev/null';
        exec { $AGENT } $AGENT, '-D', '-t', '300', '-a', $sock or POSIX::_exit(127);
    }
    for (1 .. 100) {
        return $sock if -S $sock && IO::Socket::UNIX->new(Peer => $sock);    # it answers
        select undef, undef, undef, 0.05;
    }
    fail('ssh-agent did not start');
}

# ssh-agent signs the bytes it is given with plain ed25519, which is exactly
# what the app checks (unlike "ssh-keygen -Y sign", which wraps them first).
sub agent_sign {
    my ($sock, $blob, $data) = @_;
    my $s = IO::Socket::UNIX->new(Peer => $sock) or fail("cannot reach ssh-agent: $!");
    binmode $s;
    my $ask = pack('C N/a* N/a* N', 13, $blob, $data, 0);
    print $s pack('N/a*', $ask);
    $s->flush;
    my $take = sub {
        my ($n) = @_;
        my $got = '';
        while (length $got < $n) {
            my $r = read $s, $got, $n - length $got, length $got;
            fail('ssh-agent did not answer') unless $r;
        }
        return $got;
    };
    my $len = unpack 'N', $take->(4);
    fail('ssh-agent did not sign') if $len < 1 || $len > 4096;
    my $reply = $take->($len);
    fail('ssh-agent did not sign') unless ord $reply == 14;
    my $want = pack 'N/a* N', 'ssh-ed25519', 64;
    my $body = eval { unpack 'N/a*', substr $reply, 1 } // '';
    fail('ssh-agent gave an unexpected answer')
        unless length $body == length($want) + 64 && index($body, $want) == 0;
    return substr $body, -64;
}

sub sign {
    my ($which, @paths) = @_;
    my ($file) = @{ $KEY{$which} };
    fail("there is no $which key in $DIR. Run \"create\" first, or copy the folder back from "
        . 'your backup.') unless -f $file && -f "$file.pub";
    my ($raw, $blob) = public_half($file);
    # A key copied back from a USB stick may come back readable by others, and
    # ssh-add ignores such a key.
    if ((stat $file)[2] & 077) {
        chmod 0600, $file or fail("cannot make $file private again: $!");
    }
    # A path is shown too, and a download may be called anything: refuse one that
    # could make this window show something else, before any of it is printed.
    for my $i (0 .. $#paths) {
        my $name = $paths[$i];
        fail('the name or folder of file ' . ($i + 1) . ' on your command line has an odd '
            . 'character or a row of spaces in it. Nothing was signed. Rename it in the Finder and try again.')
            unless utf8::decode($name)
            && $name !~ /(?![\x{200c}\x{200d}])[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]|[\p{Zs}\x{115f}\x{1160}\x{2800}\x{3164}\x{ffa0}\x{200c}\x{200d}]{3}/;
    }
    my (@lists, %ver, %seen);
    for my $p (@paths) {
        stat $p or fail("cannot open $p: " . why());
        fail("$p is not a file") unless -f _;
        fail("$p is too big for an update list") if -s $p > 200_000;
        my $bytes = slurp($p);    # these bytes are shown and signed, the file is not read again
        fail("$p is the same list as $seen{$bytes}. Give each list once.") if $seen{$bytes};
        $seen{$bytes} = $p;
        push @lists, [$p, $bytes];
        my $v = show($p, $bytes, $raw);
        $ver{$v} = 1;
        fail('these lists are for different versions; sign them one at a time') if keys %ver > 1;
        # One answer for each list, right under what it says. Anything typed
        # before it was shown does not count.
        POSIX::tcflush(0, POSIX::TCIFLUSH());
        print "\nCompare the fingerprint with the one Neo gave you. Every installed app will trust\n",
            "what you sign.\nTo sign ", (@paths > 1 ? 'list ' . @lists . ' of ' . @paths : 'it'),
            " with the $which key, type the version ($v): ";
        my $said = <STDIN> // '';
        $said =~ s/\A\s+|\s+\z//g;
        fail('nothing was signed.') if $said ne $v;
    }

    my $sock = start_agent();
    {
        local $ENV{SSH_AUTH_SOCK} = $sock;
        system { $ADD } $ADD, '-q', $file;
        fail('the key was not opened, nothing was signed.') if $? != 0;
    }
    my @sigs = map { agent_sign($sock, $blob, $_->[1]) } @lists;
    stop_agent();
    print "\nSIGNED. Send this back to Neo (not secret):\n";
    for my $i (0 .. $#lists) {
        my $out = "$lists[$i][0].sig";
        unlink $out;
        write_new($out, encode_base64($sigs[$i], ''));
        print "  $out\n";
    }
}

# -------------------------------------------------------------------- main

require POSIX;
fail('run this as yourself, without sudo.') if $> == 0;
fail('HOME is not set') unless ($ENV{HOME} // '') =~ m{\A/};
-x $_ or fail("$_ is missing on this machine") for $KEYGEN, $AGENT, $ADD;
my $cmd = shift @ARGV // '';
if ($cmd eq 'create' && !@ARGV) {
    create();
}
elsif ($cmd eq 'sign') {
    my $which = @ARGV && $ARGV[0] eq '--spare' ? (shift @ARGV, 'spare')[1] : 'current';
    @ARGV or fail('say which file to sign, for example: sign ~/Downloads/manifest.json');
    sign($which, @ARGV);
}
else {
    print STDERR "Use:\n  perl neo_update_key.pl create\n"
        . "  perl neo_update_key.pl sign [--spare] manifest.json [another.json]\n";
    exit 2;
}
